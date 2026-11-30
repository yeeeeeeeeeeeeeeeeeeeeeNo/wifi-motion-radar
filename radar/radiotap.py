"""Pure-Python IEEE 802.11 Radiotap & MAC header parser + Probe Request frame builder.

All field sizes and alignment rules follow the official Radiotap specification
(https://www.radiotap.org/fields/defined). Bounds-checked against truncated frames.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

# Radiotap present bit indices -> (size_bytes, alignment_bytes)
# Only standard fixed fields up to bit 14 are needed to reach Antenna Signal / Channel / Rate.
_RT_FIELDS: dict[int, Tuple[int, int]] = {
    0: (8, 8),   # TSFT
    1: (1, 1),   # Flags
    2: (1, 1),   # Rate
    3: (4, 2),   # Channel (uint16 freq, uint16 flags)
    4: (2, 2),   # FHSS
    5: (1, 1),   # dBm Antenna Signal (int8)
    6: (1, 1),   # dBm Antenna Noise (int8)
    7: (2, 2),   # Lock Quality
    8: (2, 2),   # TX Attenuation
    9: (2, 2),   # dB TX Attenuation
    10: (1, 1),  # dBm TX Power
    11: (1, 1),  # Antenna index (uint8)
    12: (1, 1),  # dB Antenna Signal
    13: (1, 1),  # dB Antenna Noise
    14: (2, 2),  # RX Flags
}

_RT_EXT_BIT = 31
_RT_RADIOTAP_NS_BIT = 29
_RT_VENDOR_NS_BIT = 30


@dataclass
class RadiotapPacket:
    timestamp: float
    rssi_dbm: Optional[int] = None
    antenna_rssi: List[int] = field(default_factory=list)
    noise_dbm: Optional[int] = None
    freq_mhz: Optional[int] = None
    rate_mbps: Optional[float] = None
    frame_type: int = -1
    frame_subtype: int = -1
    addr1: str = ""
    addr2: str = ""
    addr3: str = ""
    is_vht_bfi: bool = False
    raw_len: int = 0


def _align(offset: int, alignment: int) -> int:
    rem = offset % alignment
    return offset if rem == 0 else offset + (alignment - rem)


def format_mac(raw: bytes) -> str:
    if len(raw) != 6:
        return ""
    return ":".join(f"{b:02x}" for b in raw)


def parse_mac(mac_str: str) -> bytes:
    cleaned = mac_str.strip().lower().replace("-", ":")
    parts = cleaned.split(":")
    if len(parts) != 6:
        raise ValueError(f"Invalid MAC address: {mac_str!r}")
    return bytes(int(p, 16) for p in parts)


def parse_radiotap_frame(raw: bytes, timestamp: float) -> Optional[RadiotapPacket]:
    """Parse an IEEE 802.11 frame prefixed with a Linux Radiotap header."""
    if len(raw) < 8:
        return None

    version, _pad, rt_len = struct.unpack_from("<BBH", raw, 0)
    if version != 0 or rt_len < 8 or rt_len > len(raw):
        return None

    # Read all chained present bitmasks (bit 31 set => another uint32 follows).
    present_words: List[int] = []
    pos = 4
    while True:
        if pos + 4 > rt_len:
            return None
        word = struct.unpack_from("<I", raw, pos)[0]
        present_words.append(word)
        pos += 4
        if not (word & (1 << _RT_EXT_BIT)):
            break
        if len(present_words) > 16:
            return None

    pkt = RadiotapPacket(timestamp=timestamp, raw_len=len(raw))

    # Walk each present word (extended words carry per-antenna RSSI on iwlwifi).
    for word_idx, word in enumerate(present_words):
        # Stop if a vendor namespace appears in an extended word because layout is vendor-specific.
        if word_idx > 0 and (word & (1 << _RT_VENDOR_NS_BIT)):
            break
        if word_idx > 0 and (word & (1 << _RT_RADIOTAP_NS_BIT)):
            continue

        for bit in range(15):
            if not (word & (1 << bit)):
                continue
            size, align = _RT_FIELDS[bit]
            pos = _align(pos, align)
            if pos + size > rt_len:
                break

            if bit == 2:  # Rate in 500 kbps units
                rate_raw = raw[pos]
                pkt.rate_mbps = rate_raw * 0.5
            elif bit == 3:  # Channel freq + flags
                freq, _flags = struct.unpack_from("<HH", raw, pos)
                if 2000 <= freq <= 7125:
                    pkt.freq_mhz = freq
            elif bit == 5:  # dBm Antenna Signal (int8)
                sig = struct.unpack_from("<b", raw, pos)[0]
                if -120 <= sig <= 10:
                    if pkt.rssi_dbm is None:
                        pkt.rssi_dbm = sig
                    pkt.antenna_rssi.append(sig)
            elif bit == 6:  # dBm Antenna Noise (int8)
                noise = struct.unpack_from("<b", raw, pos)[0]
                if -128 <= noise <= 0:
                    pkt.noise_dbm = noise

            pos += size

    # Parse 802.11 MAC header immediately after Radiotap header.
    dot11 = raw[rt_len:]
    if len(dot11) < 10:
        return pkt

    fc = struct.unpack_from("<H", dot11, 0)[0]
    pkt.frame_type = (fc >> 2) & 0x3
    pkt.frame_subtype = (fc >> 4) & 0xF

    if len(dot11) >= 10:
        pkt.addr1 = format_mac(dot11[4:10])
    if len(dot11) >= 16:
        pkt.addr2 = format_mac(dot11[10:16])
    if len(dot11) >= 22:
        pkt.addr3 = format_mac(dot11[16:22])

    # Detect IEEE 802.11ac VHT Compressed Beamforming Report (Management Action No-Ack:
    # type=0, subtype=14, Category=21 [VHT], VHT Action=0 [Compressed Beamforming]).
    if pkt.frame_type == 0 and pkt.frame_subtype == 14 and len(dot11) >= 26:
        category = dot11[24]
        action = dot11[25]
        if category == 21 and action == 0:
            pkt.is_vht_bfi = True

    return pkt


def build_probe_request_frame(
    target_bssid: str,
    src_mac: str,
    ssid: str = "",
    seq_num: int = 0,
) -> bytes:
    """Build a minimal Radiotap-prefixed 802.11 Probe Request to elicit router replies.

    Used only when --inject is explicitly enabled on an injection-capable Linux NIC.
    """
    dst = parse_mac(target_bssid)
    src = parse_mac(src_mac)

    # Minimal 8-byte Radiotap TX header (version=0, pad=0, len=8, present=0).
    radiotap = struct.pack("<BBHI", 0, 0, 8, 0)

    # 802.11 Management Probe Request: FC = 0x0040 (type=0, subtype=4)
    fc = 0x0040
    duration = 0
    seq_ctrl = (seq_num & 0x0FFF) << 4
    mac_hdr = struct.pack("<HH6s6s6sH", fc, duration, dst, src, dst, seq_ctrl)

    # Tagged parameters: SSID (tag 0) + Supported Rates (tag 1: 1, 2, 5.5, 11, 6, 12, 24 Mbps)
    ssid_bytes = ssid.encode("utf-8")[:32]
    ie_ssid = struct.pack("<BB", 0, len(ssid_bytes)) + ssid_bytes
    rates = bytes([0x82, 0x84, 0x8B, 0x96, 0x0C, 0x18, 0x30, 0x60])
    ie_rates = struct.pack("<BB", 1, len(rates)) + rates

    return radiotap + mac_hdr + ie_ssid + ie_rates
