"""Seed catalog generator for **Voltline Components** (fictional Berlin electronics distributor).

``build_catalog()`` returns a ``SeedCatalog`` with about 600 SKUs: E12 resistors, capacitors,
LEDs, semiconductors, dev boards, sensors, connectors, cables, power, lighting, tools and test
equipment. Output is fully deterministic: there is no randomness, and stock levels derive from a
SHA-256 of the SKU, so the generator can be snapshot-tested (count + digest).

Names and tags are searchable in plain ASCII. Unicode unit symbols (Ω, µ) only ever appear next
to an ASCII spelling, e.g. ``"Resistor 10kΩ (10k ohm) 0.25W 1% metal film — pack of 10"`` with
tags ``["resistor", "10k", "10kohm", "ohm", ...]``.
"""

from __future__ import annotations

import hashlib
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ..protocol.models import ProductInput
from .models import PolicyOverrides, SeedCatalog, ShippingPolicy, VendorProfile, VolumeTier

VENDOR_ID = "voltline-components"
CURRENCY = "EUR"

E12 = (10, 12, 15, 18, 22, 27, 33, 39, 47, 56, 68, 82)
E6 = (10, 15, 22, 33, 47, 68)
DECADES = (1, 10, 100, 1000, 10000)

EU_ONLY = ["DE", "AT", "NL", "BE", "FR", "PL", "CZ", "DK", "SE", "FI", "IT", "ES"]
"""Loose lithium cells ship within the EU only (no CH, NO, GB)."""

IN_STOCK_ALWAYS = frozenset({
    "VLT-RES-025W-10K-P10", "VLT-RES-025W-10K-P100", "VLT-RES-050W-10K-P10",
    "VLT-PB-20000-PD45", "VLT-PB-20000-PD65", "VLT-HL-STW-H400", "VLT-HL-STW-H900R",
    "VLT-MT-ZW15", "VLT-MT-ZW9",
})


# --------------------------------------------------------------------------- helpers


def _hash(sku: str) -> int:
    return int.from_bytes(hashlib.sha256(sku.encode("ascii")).digest()[:4], "big")


def _stock(sku: str, lo: int, hi: int) -> int:
    """Deterministic stock level in ``[lo, hi]``; about 1.5 % of SKUs are out of stock."""
    h = _hash(sku)
    if h % 67 == 0 and sku not in IN_STOCK_ALWAYS:
        return 0
    return lo + (h // 67) % (hi - lo + 1)


def _money(value: Decimal | str | float | int) -> str:
    return str(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _round_005(value: Decimal) -> str:
    """Round to the nearest 0.05 (distributor-style price points)."""
    return _money((value / Decimal("0.05")).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * Decimal("0.05"))


def _num(value: Decimal | int | float | str) -> str:
    """``Decimal('4.70') -> '4.7'``, ``Decimal('10') -> '10'``."""
    d = Decimal(str(value)).normalize()
    text = format(d, "f")
    return text


def _attr_num(value: Decimal | str) -> int | float:
    d = Decimal(str(value))
    return int(d) if d == d.to_integral_value() else float(d)


def _dedupe(tags: list[str]) -> list[str]:
    seen: list[str] = []
    for t in tags:
        t = t.strip().lower()
        if t and t not in seen:
            seen.append(t)
    return seen[:30]


class _Builder:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, sku: str, name: str, category: str, price: str, *, description: str, tags: list[str],
            attributes: dict[str, Any], family: str, stock: tuple[int, int], brand: str = "Voltline",
            ships_to: list[str] | None = None) -> None:
        item: dict[str, Any] = {
            "sku": sku, "name": name, "description": description, "category": category,
            "tags": _dedupe(tags), "brand": brand, "price": price, "currency": CURRENCY,
            "stock": _stock(sku, *stock), "attributes": attributes, "family": family,
        }
        if ships_to is not None:
            item["ships_to"] = ships_to
        self.items.append(item)


# --------------------------------------------------------------------------- passive components


def _ohm_labels(ohm: int) -> tuple[str, str]:
    """``(human, rkm)``: 4700 -> ('4.7k', '4K7'); 10000 -> ('10k', '10K'); 220 -> ('220', '220R')."""
    if ohm < 1000:
        return str(ohm), f"{ohm}R"
    if ohm < 1_000_000:
        k = Decimal(ohm) / 1000
        human = f"{_num(k)}k"
        if k < 10:
            whole, frac = divmod(int(k * 10), 10)
            return human, f"{whole}K{frac}"
        return human, f"{int(k)}K"
    m = Decimal(ohm) / 1_000_000
    human = f"{_num(m)}M"
    whole, frac = divmod(int(m * 10), 10)
    return human, f"{whole}M{frac}"


def _resistor_values(series: tuple[int, ...]) -> list[int]:
    return [v * d for d in DECADES for v in series] + [1_000_000]


RESISTOR_RANGES = (
    # (power label, power_w, sku code, series, pack, price, stock range)
    ("0.25W", 0.25, "025W", E12, 10, "0.35", (800, 9000)),
    ("0.5W", 0.5, "050W", E12, 10, "0.55", (400, 5000)),
    ("1W", 1.0, "100W", E6, 10, "0.95", (200, 2500)),
    ("0.25W", 0.25, "025W", E12, 100, "1.95", (150, 2000)),
)
POWER_WORDS = {"0.25W": "quarter-watt", "0.5W": "half-watt", "1W": "1-watt"}


def _resistors(b: _Builder) -> None:
    for label, watts, code, series, pack, price, stock in RESISTOR_RANGES:
        family = f"VLT-RES-{code}-P{pack}"
        for ohm in _resistor_values(series):
            human, rkm = _ohm_labels(ohm)
            hl = human.lower()
            b.add(
                f"VLT-RES-{code}-{rkm}-P{pack}",
                f"Resistor {human}Ω ({human} ohm) {label} 1% metal film — pack of {pack}",
                "resistors", price,
                description=(f"{human} ohm ({ohm} Ω) metal film resistor, {label}, 1% tolerance, axial through-hole, "
                             f"colour-coded. Pack of {pack}."),
                tags=["resistor", "resistors", "ohm", "metal-film", "through-hole", "axial", hl, f"{hl}ohm",
                      f"{hl}-ohm", rkm.lower(), str(ohm), f"{ohm}ohm", label.lower(), POWER_WORDS[label],
                      f"pack-of-{pack}"],
                attributes={"resistance_ohm": ohm, "power_w": watts, "tolerance_pct": 1, "pack_size": pack,
                            "technology": "metal film", "mounting": "through-hole", "rkm_code": rkm},
                family=family, stock=stock,
            )
    for code, label, per_value, price in (("025W", "0.25W", 10, "12.90"), ("050W", "0.5W", 5, "11.90")):
        values = len(_resistor_values(E12))
        b.add(
            f"VLT-RES-KIT-{code}-{values * per_value}",
            f"Resistor kit {label} 1% metal film — {values} values x {per_value} ({values * per_value} pcs)",
            "resistors", price,
            description=(f"Assortment of {values} E12 values from 10 ohm to 1M ohm, {per_value} of each, {label} 1% "
                         "metal film, in a labelled storage box."),
            tags=["resistor", "resistors", "kit", "assortment", "e12", "ohm", "metal-film", label.lower()],
            attributes={"power_w": 0.25 if code == "025W" else 0.5, "tolerance_pct": 1,
                        "pack_size": values * per_value, "values": values, "technology": "metal film"},
            family="VLT-RES-KIT", stock=(40, 400),
        )


def _potentiometers(b: _Builder) -> None:
    for ohm in (1000, 5000, 10000, 50000, 100000, 500000, 1_000_000):
        human, _ = _ohm_labels(ohm)
        hl = human.lower()
        for taper, letter, extra in (("linear", "B", "0.00"), ("logarithmic", "A", "0.10")):
            b.add(
                f"VLT-POT-16-{letter}{human.upper().replace('.', '')}",
                f"Potentiometer {human}Ω ({human} ohm) {taper} ({letter}) 16 mm rotary, 6 mm shaft",
                "potentiometers", _money(Decimal("0.95") + Decimal(extra)),
                description=(f"Single-gang 16 mm rotary potentiometer, {human} ohm, {taper} taper ({letter}), "
                             "knurled 6 mm shaft, PCB pins."),
                tags=["potentiometer", "pot", "rotary", taper, hl, f"{hl}ohm", "ohm", "variable-resistor"],
                attributes={"resistance_ohm": ohm, "taper": taper, "body_mm": 16, "shaft_mm": 6},
                family="VLT-POT-16", stock=(150, 1500),
            )
    for ohm in (100, 500, 1000, 2000, 5000, 10000, 20000, 50000, 100000, 200000, 500000, 1_000_000):
        human, _ = _ohm_labels(ohm)
        hl = human.lower()
        b.add(
            f"VLT-TRIM-25T-{human.upper().replace('.', '')}-P5",
            f"Trimmer potentiometer {human}Ω ({human} ohm) 25-turn — pack of 5",
            "potentiometers", "2.40",
            description=f"Multi-turn (25 turns) cermet trimmer, {human} ohm, top adjust, 0.5 W. Pack of 5.",
            tags=["trimmer", "trimpot", "potentiometer", "multi-turn", hl, f"{hl}ohm", "ohm"],
            attributes={"resistance_ohm": ohm, "turns": 25, "power_w": 0.5, "pack_size": 5},
            family="VLT-TRIM-25T", stock=(100, 1200),
        )


CERAMIC_PF = (10, 22, 33, 47, 100, 220, 470, 1000, 2200, 4700, 10000, 22000, 47000, 100000, 220000, 470000,
              1_000_000)


def _cap_code(pf: int) -> str:
    digits = str(pf)
    return digits[:2] + str(len(digits) - 2)


def _ceramic_labels(pf: int) -> tuple[str, str, str | None]:
    """``(human, ascii, alt_uF)``: 100000 -> ('100nF', '100nF', '0.1uF'); 1000000 -> ('1µF', '1uF', '1uF')."""
    if pf < 1000:
        return f"{pf}pF", f"{pf}pF", None
    if pf < 1_000_000:
        nf = _num(Decimal(pf) / 1000)
        return f"{nf}nF", f"{nf}nF", f"{_num(Decimal(pf) / 1_000_000)}uF"
    uf = _num(Decimal(pf) / 1_000_000)
    return f"{uf}µF", f"{uf}uF", f"{uf}uF"


def _ceramics(b: _Builder) -> None:
    for volts in (50, 100):
        for pf in CERAMIC_PF:
            human, ascii_, alt = _ceramic_labels(pf)
            code = _cap_code(pf)
            base = Decimal("0.60") if pf <= 100000 else Decimal("0.95")
            if volts == 100:
                base += Decimal("0.25")
            alt_text = f"{alt}, " if alt else ""
            dielectric = "C0G" if pf <= 1000 else "X7R"
            b.add(
                f"VLT-CAP-CER-{code}-{volts}V-P10",
                f"Ceramic capacitor {human} ({alt_text}code {code}) {volts}V — pack of 10",
                "capacitors", _money(base),
                description=(f"Multilayer ceramic capacitor (MLCC), {ascii_}, {volts} V, {dielectric} dielectric, "
                             "2.54 mm radial leads. Pack of 10."),
                tags=["capacitor", "capacitors", "ceramic", "mlcc", ascii_.lower(), code, f"{volts}v",
                      *([alt.lower()] if alt else []), "through-hole", "pack-of-10"],
                attributes={"capacitance_pf": pf, "capacitance_uf": float(Decimal(pf) / 1_000_000),
                            "voltage_v": volts, "dielectric": dielectric, "pack_size": 10, "code": code},
                family=f"VLT-CAP-CER-{volts}V", stock=(300, 4000),
            )


ELECTROLYTIC_UF = ("1", "2.2", "4.7", "10", "22", "47", "100", "220", "470", "1000", "2200", "4700")


def _uf_code(uf: str) -> str:
    d = Decimal(uf)
    if d < 10:
        whole, frac = divmod(int(d * 10), 10)
        return f"{whole}U{frac}"
    return f"{int(d)}U"


def _electrolytics(b: _Builder) -> None:
    for volts in (16, 25, 35, 50, 63):
        for uf in ELECTROLYTIC_UF:
            cv = Decimal(uf) * volts
            price = _round_005(Decimal("0.60") + cv * Decimal("0.00004"))
            b.add(
                f"VLT-CAP-EL-{_uf_code(uf)}-{volts}V-P5",
                f"Electrolytic capacitor {uf}µF ({uf}uF) {volts}V 105°C — pack of 5",
                "capacitors", price,
                description=(f"Radial aluminium electrolytic capacitor, {uf} uF, {volts} V, 105 °C, low ESR, "
                             "20% tolerance. Pack of 5."),
                tags=["capacitor", "capacitors", "electrolytic", "aluminium", "radial", f"{uf}uf", f"{volts}v",
                      "105c", "low-esr", "pack-of-5"],
                attributes={"capacitance_uf": _attr_num(uf), "voltage_v": volts, "temp_rating_c": 105,
                            "tolerance_pct": 20, "pack_size": 5},
                family=f"VLT-CAP-EL-{volts}V", stock=(200, 3000),
            )


# --------------------------------------------------------------------------- semiconductors & LEDs

SEMICONDUCTORS = (
    # sku, name, price, pack, tags, attributes
    ("VLT-DIO-1N4148-P25", "Small-signal diode 1N4148 100V 200mA — pack of 25", "1.20", 25,
     ["diode", "1n4148", "signal", "switching"], {"type": "small-signal diode", "voltage_v": 100, "current_a": 0.2}),
    ("VLT-DIO-1N4007-P25", "Rectifier diode 1N4007 1000V 1A — pack of 25", "1.40", 25,
     ["diode", "1n4007", "rectifier"], {"type": "rectifier diode", "voltage_v": 1000, "current_a": 1.0}),
    ("VLT-DIO-1N5819-P10", "Schottky diode 1N5819 40V 1A — pack of 10", "1.60", 10,
     ["diode", "1n5819", "schottky"], {"type": "schottky diode", "voltage_v": 40, "current_a": 1.0}),
    ("VLT-DIO-UF4007-P10", "Fast recovery diode UF4007 1000V 1A — pack of 10", "1.50", 10,
     ["diode", "uf4007", "fast-recovery"], {"type": "fast recovery diode", "voltage_v": 1000, "current_a": 1.0}),
    ("VLT-TRN-BC547-P10", "NPN transistor BC547 45V 100mA TO-92 — pack of 10", "0.90", 10,
     ["transistor", "bc547", "npn", "bjt", "to-92"], {"type": "NPN BJT", "voltage_v": 45, "current_a": 0.1}),
    ("VLT-TRN-BC557-P10", "PNP transistor BC557 45V 100mA TO-92 — pack of 10", "0.90", 10,
     ["transistor", "bc557", "pnp", "bjt", "to-92"], {"type": "PNP BJT", "voltage_v": 45, "current_a": 0.1}),
    ("VLT-TRN-2N2222A-P10", "NPN transistor 2N2222A 40V 800mA TO-92 — pack of 10", "1.20", 10,
     ["transistor", "2n2222", "2n2222a", "npn", "bjt"], {"type": "NPN BJT", "voltage_v": 40, "current_a": 0.8}),
    ("VLT-TRN-2N3904-P10", "NPN transistor 2N3904 40V 200mA TO-92 — pack of 10", "0.95", 10,
     ["transistor", "2n3904", "npn", "bjt"], {"type": "NPN BJT", "voltage_v": 40, "current_a": 0.2}),
    ("VLT-TRN-2N3906-P10", "PNP transistor 2N3906 40V 200mA TO-92 — pack of 10", "0.95", 10,
     ["transistor", "2n3906", "pnp", "bjt"], {"type": "PNP BJT", "voltage_v": 40, "current_a": 0.2}),
    ("VLT-TRN-TIP120-P5", "Darlington transistor TIP120 60V 5A TO-220 — pack of 5", "2.90", 5,
     ["transistor", "tip120", "darlington", "npn", "to-220"], {"type": "NPN Darlington", "voltage_v": 60,
                                                                "current_a": 5.0}),
    ("VLT-FET-N60V30A-P5", "N-channel logic-level MOSFET 60V 30A TO-220 — pack of 5", "3.90", 5,
     ["mosfet", "n-channel", "logic-level", "to-220", "transistor"], {"type": "N-MOSFET", "voltage_v": 60,
                                                                       "current_a": 30.0}),
    ("VLT-FET-P60V12A-P5", "P-channel MOSFET -60V 12A TO-220 — pack of 5", "4.20", 5,
     ["mosfet", "p-channel", "to-220", "transistor"], {"type": "P-MOSFET", "voltage_v": 60, "current_a": 12.0}),
    ("VLT-FET-N100V33A-P5", "N-channel MOSFET 100V 33A TO-220 — pack of 5", "4.50", 5,
     ["mosfet", "n-channel", "to-220", "transistor"], {"type": "N-MOSFET", "voltage_v": 100, "current_a": 33.0}),
    ("VLT-REG-7805-P5", "Linear voltage regulator 7805 5V 1.5A TO-220 — pack of 5", "2.40", 5,
     ["regulator", "voltage-regulator", "7805", "5v", "linear", "to-220"], {"type": "linear regulator",
                                                                             "voltage_v": 5, "current_a": 1.5}),
    ("VLT-REG-7812-P5", "Linear voltage regulator 7812 12V 1.5A TO-220 — pack of 5", "2.40", 5,
     ["regulator", "voltage-regulator", "7812", "12v", "linear", "to-220"], {"type": "linear regulator",
                                                                              "voltage_v": 12, "current_a": 1.5}),
    ("VLT-REG-LDO33-P10", "LDO regulator 1117-type 3.3V 800mA SOT-223 — pack of 10", "2.90", 10,
     ["regulator", "ldo", "3.3v", "1117", "sot-223"], {"type": "LDO regulator", "voltage_v": 3.3, "current_a": 0.8}),
    ("VLT-REG-LDO50-P10", "LDO regulator 1117-type 5.0V 800mA SOT-223 — pack of 10", "2.90", 10,
     ["regulator", "ldo", "5v", "1117", "sot-223"], {"type": "LDO regulator", "voltage_v": 5, "current_a": 0.8}),
    ("VLT-REG-ADJ317-P5", "Adjustable regulator 317-type 1.2-37V 1.5A TO-220 — pack of 5", "2.90", 5,
     ["regulator", "adjustable", "317", "linear", "to-220"], {"type": "adjustable regulator", "voltage_v": 37,
                                                               "current_a": 1.5}),
    ("VLT-REG-REF25-P10", "Shunt voltage reference 431-type 2.5V TO-92 — pack of 10", "1.90", 10,
     ["voltage-reference", "431", "shunt", "2.5v", "to-92"], {"type": "shunt reference", "voltage_v": 2.5,
                                                               "current_a": 0.1}),
)
ZENER_VOLTS = ("3.3", "4.7", "5.1", "5.6", "6.8", "9.1", "12", "15")


def _semiconductors(b: _Builder) -> None:
    for sku, name, price, pack, tags, attrs in SEMICONDUCTORS:
        b.add(sku, name, "semiconductors", price,
              description=f"{name.split(' — ')[0]}. Through-hole or standard package, datasheet-equivalent part. "
                          f"Pack of {pack}.",
              tags=[*tags, "semiconductor", f"pack-of-{pack}"], attributes={**attrs, "pack_size": pack},
              family=f"VLT-{sku.split('-')[1]}", stock=(150, 3000))
    for v in ZENER_VOLTS:
        code = v.replace(".", "V") if "." in v else f"{v}V"
        b.add(f"VLT-ZD-{code}-P10", f"Zener diode {v}V 0.5W DO-35 — pack of 10", "semiconductors", "0.90",
              description=f"{v} V zener diode, 0.5 W, 5% tolerance, DO-35 glass package. Pack of 10.",
              tags=["diode", "zener", f"{v}v", "0.5w", "do-35", "semiconductor", "pack-of-10"],
              attributes={"type": "zener diode", "voltage_v": _attr_num(v), "power_w": 0.5, "pack_size": 10},
              family="VLT-ZD", stock=(150, 2000))


LED_COLOURS = (
    # code, name, attributes, premium
    ("RED", "red", {"wavelength_nm": 625, "forward_voltage_v": 2.0}, "0.00"),
    ("GRN", "green", {"wavelength_nm": 525, "forward_voltage_v": 3.0}, "0.00"),
    ("BLU", "blue", {"wavelength_nm": 470, "forward_voltage_v": 3.1}, "0.40"),
    ("YLW", "yellow", {"wavelength_nm": 590, "forward_voltage_v": 2.1}, "0.00"),
    ("ORG", "orange", {"wavelength_nm": 605, "forward_voltage_v": 2.1}, "0.00"),
    ("WHT", "white", {"colour_temp_k": 6500, "forward_voltage_v": 3.1}, "0.40"),
    ("WWH", "warm white", {"colour_temp_k": 3000, "forward_voltage_v": 3.1}, "0.40"),
)


def _leds(b: _Builder) -> None:
    for size, base in (("3MM", "1.60"), ("5MM", "1.90"), ("10MM", "3.90")):
        mm = int(size[:-2])
        for code, colour, attrs, premium in LED_COLOURS:
            b.add(
                f"VLT-LED-{size}-{code}-P25",
                f"LED {mm}mm {colour} diffused — pack of 25",
                "leds", _money(Decimal(base) + Decimal(premium)),
                description=f"{mm} mm through-hole LED, {colour}, diffused lens, 20 mA. Pack of 25.",
                tags=["led", "leds", f"{mm}mm", colour.replace(" ", "-"), *colour.split(), "diffused",
                      "through-hole", "pack-of-25"],
                attributes={"colour": colour, "diameter_mm": mm, "current_ma": 20, "pack_size": 25, **attrs},
                family=f"VLT-LED-{size}", stock=(200, 3000),
            )
    for code, colour, attrs, premium in LED_COLOURS:
        b.add(
            f"VLT-LED-5MM-{code}-P100", f"LED 5mm {colour} diffused — pack of 100", "leds",
            _money(Decimal("5.90") + Decimal(premium) * 2),
            description=f"Value pack of 100 x 5 mm {colour} diffused through-hole LEDs, 20 mA.",
            tags=["led", "leds", "5mm", colour.replace(" ", "-"), *colour.split(), "value-pack", "pack-of-100"],
            attributes={"colour": colour, "diameter_mm": 5, "current_ma": 20, "pack_size": 100, **attrs},
            family="VLT-LED-5MM", stock=(80, 900),
        )
    b.add("VLT-LED-5MM-UV-P25", "LED 5mm UV 395nm clear — pack of 25", "leds", "3.40",
          description="5 mm ultraviolet LED, 395 nm, clear lens, for curing and fluorescence. Pack of 25.",
          tags=["led", "leds", "uv", "ultraviolet", "395nm", "5mm", "pack-of-25"],
          attributes={"colour": "ultraviolet", "diameter_mm": 5, "wavelength_nm": 395, "pack_size": 25},
          family="VLT-LED-5MM", stock=(80, 900))
    for kind, label in (("CC", "common cathode"), ("CA", "common anode")):
        b.add(f"VLT-LED-5MM-RGB{kind}-P10", f"RGB LED 5mm {label} — pack of 10", "leds", "2.90",
              description=f"Four-lead 5 mm RGB LED, {label}, diffused lens. Pack of 10.",
              tags=["led", "rgb", "5mm", label.replace(" ", "-"), "multicolour", "pack-of-10"],
              attributes={"colour": "RGB", "diameter_mm": 5, "wiring": label, "pack_size": 10},
              family="VLT-LED-RGB", stock=(100, 1200))
    for metres, price in ((1, "7.90"), (2, "13.90"), (5, "29.90")):
        b.add(f"VLT-LED-STRIP-ARGB60-{metres}M", f"Addressable RGB LED strip 60 LEDs/m 5V — {metres} m",
              "leds", price,
              description=(f"Individually addressable RGB LED strip, 60 LEDs per metre, 5 V, single-wire data, "
                           f"self-adhesive, {metres} m reel."),
              tags=["led", "led-strip", "addressable", "rgb", "5v", f"{metres}m", "neopixel-compatible"],
              attributes={"leds_per_m": 60, "length_m": float(metres), "voltage_v": 5, "ip_rating": "IP30"},
              family="VLT-LED-STRIP-ARGB60", stock=(40, 500))


# --------------------------------------------------------------------------- boards, sensors, displays, motors

DEV_BOARDS = (
    ("VLT-DEV-NOVA8", "Voltline Nova 8 dev board (8-bit, 16 MHz, USB-C)", "14.90",
     {"mcu_bits": 8, "clock_mhz": 16, "flash_kb": 32, "ram_kb": 2, "logic_v": 5, "gpio_count": 20, "usb_c": True},
     ["microcontroller", "8-bit", "5v"]),
    ("VLT-DEV-NOVA8-MINI", "Voltline Nova 8 Mini dev board (breadboard-friendly)", "9.90",
     {"mcu_bits": 8, "clock_mhz": 16, "flash_kb": 32, "ram_kb": 2, "logic_v": 5, "gpio_count": 22, "usb_c": True},
     ["microcontroller", "8-bit", "mini", "breadboard"]),
    ("VLT-DEV-NOVA32", "Voltline Nova 32 dev board (32-bit, 120 MHz, 512 KB flash)", "19.90",
     {"mcu_bits": 32, "clock_mhz": 120, "flash_kb": 512, "ram_kb": 192, "logic_v": 3.3, "gpio_count": 36,
      "usb_c": True}, ["microcontroller", "32-bit", "3.3v"]),
    ("VLT-DEV-NOVA32-H", "Voltline Nova 32 dev board with soldered headers", "21.90",
     {"mcu_bits": 32, "clock_mhz": 120, "flash_kb": 512, "ram_kb": 192, "logic_v": 3.3, "gpio_count": 36,
      "usb_c": True, "headers": "soldered"}, ["microcontroller", "32-bit", "headers"]),
    ("VLT-DEV-NOVAAIR", "Voltline Nova Air Wi-Fi + BLE dev board (dual-core 240 MHz)", "11.90",
     {"mcu_bits": 32, "clock_mhz": 240, "flash_kb": 4096, "ram_kb": 520, "logic_v": 3.3, "wifi": True, "ble": True,
      "usb_c": True}, ["microcontroller", "wifi", "wi-fi", "ble", "bluetooth", "iot"]),
    ("VLT-DEV-NOVAAIR-H", "Voltline Nova Air Wi-Fi + BLE dev board with soldered headers", "12.90",
     {"mcu_bits": 32, "clock_mhz": 240, "flash_kb": 4096, "ram_kb": 520, "logic_v": 3.3, "wifi": True, "ble": True,
      "usb_c": True, "headers": "soldered"}, ["microcontroller", "wifi", "wi-fi", "ble", "iot", "headers"]),
    ("VLT-DEV-NOVAAIR-MINI", "Voltline Nova Air Mini Wi-Fi + BLE board", "8.90",
     {"mcu_bits": 32, "clock_mhz": 160, "flash_kb": 4096, "ram_kb": 400, "logic_v": 3.3, "wifi": True, "ble": True,
      "usb_c": True}, ["microcontroller", "wifi", "wi-fi", "ble", "iot", "mini"]),
    ("VLT-DEV-NOVAAIR-CAM", "Voltline Nova Air Cam (Wi-Fi + 2 MP camera)", "14.90",
     {"mcu_bits": 32, "clock_mhz": 240, "flash_kb": 4096, "ram_kb": 520, "logic_v": 3.3, "wifi": True,
      "camera_mp": 2}, ["microcontroller", "wifi", "camera", "iot"]),
    ("VLT-SBC-NOVALINUX-2G", "Voltline Nova Linux single-board computer 2 GB", "49.90",
     {"cpu_cores": 4, "clock_mhz": 1800, "ram_mb": 2048, "wifi": True, "ble": True, "usb_c": True},
     ["sbc", "single-board-computer", "linux", "2gb"]),
    ("VLT-SBC-NOVALINUX-4G", "Voltline Nova Linux single-board computer 4 GB", "64.90",
     {"cpu_cores": 4, "clock_mhz": 1800, "ram_mb": 4096, "wifi": True, "ble": True, "usb_c": True},
     ["sbc", "single-board-computer", "linux", "4gb"]),
    ("VLT-DEV-NOVA-PROTO", "Voltline Nova Proto shield with mini breadboard", "6.90",
     {"compatible_with": "Nova 8 / Nova 32"}, ["shield", "prototyping", "breadboard"]),
    ("VLT-DEV-USB-UART", "USB-C to UART serial adapter (3.3 V / 5 V)", "7.90",
     {"logic_v": "3.3/5", "usb_c": True}, ["usb", "uart", "serial", "adapter", "ftdi-alternative", "usb-c"]),
)

SENSORS = (
    ("VLT-SEN-TEMP-PROBE-1M", "Waterproof digital temperature probe 1 m (1-Wire)", "4.90",
     {"sensor": "temperature", "interface": "1-Wire", "range_c": "-55..125", "length_m": 1.0},
     ["temperature", "probe", "waterproof", "1-wire", "thermometer"]),
    ("VLT-SEN-TEMP-PROBE-3M", "Waterproof digital temperature probe 3 m (1-Wire)", "5.90",
     {"sensor": "temperature", "interface": "1-Wire", "range_c": "-55..125", "length_m": 3.0},
     ["temperature", "probe", "waterproof", "1-wire", "thermometer"]),
    ("VLT-SEN-TEMP-I2C", "Digital temperature sensor module I2C ±0.25 °C", "3.90",
     {"sensor": "temperature", "interface": "I2C", "accuracy_c": 0.25}, ["temperature", "i2c", "precision"]),
    ("VLT-SEN-TH-BASIC", "Temperature and humidity sensor module (basic)", "2.90",
     {"sensor": "temperature+humidity", "interface": "single-wire", "accuracy_c": 2.0, "accuracy_rh_pct": 5},
     ["temperature", "humidity", "basic"]),
    ("VLT-SEN-TH-PRO", "Temperature and humidity sensor I2C (±0.2 °C, ±1.8 %RH)", "8.90",
     {"sensor": "temperature+humidity", "interface": "I2C", "accuracy_c": 0.2, "accuracy_rh_pct": 1.8},
     ["temperature", "humidity", "i2c", "precision"]),
    ("VLT-SEN-BARO", "Barometric pressure and temperature sensor (I2C/SPI)", "5.90",
     {"sensor": "pressure+temperature", "interface": "I2C/SPI", "range_hpa": "300..1100"},
     ["pressure", "barometer", "altitude", "i2c", "spi"]),
    ("VLT-SEN-ENV4", "Environmental sensor: temperature, humidity, pressure, gas (I2C)", "14.90",
     {"sensor": "environmental", "interface": "I2C/SPI"}, ["temperature", "humidity", "pressure", "gas", "voc",
                                                           "air-quality"]),
    ("VLT-SEN-IMU6", "6-axis IMU accelerometer + gyroscope (I2C)", "4.90",
     {"sensor": "imu", "axes": 6, "interface": "I2C"}, ["imu", "accelerometer", "gyroscope", "motion", "6-axis"]),
    ("VLT-SEN-IMU9", "9-axis IMU with magnetometer and sensor fusion (I2C)", "19.90",
     {"sensor": "imu", "axes": 9, "interface": "I2C", "fusion": True},
     ["imu", "accelerometer", "gyroscope", "magnetometer", "compass", "9-axis"]),
    ("VLT-SEN-DIST-US", "Ultrasonic distance sensor 2-400 cm (5 V)", "2.90",
     {"sensor": "distance", "method": "ultrasonic", "range_cm": "2..400", "voltage_v": 5},
     ["distance", "ultrasonic", "range-finder", "sonar"]),
    ("VLT-SEN-DIST-TOF2", "Time-of-flight laser distance sensor 2 m (I2C)", "7.90",
     {"sensor": "distance", "method": "time-of-flight", "range_cm": "3..200", "interface": "I2C"},
     ["distance", "tof", "time-of-flight", "laser", "lidar"]),
    ("VLT-SEN-DIST-TOF4", "Time-of-flight laser distance sensor 4 m (I2C)", "11.90",
     {"sensor": "distance", "method": "time-of-flight", "range_cm": "4..400", "interface": "I2C"},
     ["distance", "tof", "time-of-flight", "laser", "lidar"]),
    ("VLT-SEN-LIGHT-LUX", "Ambient light sensor, lux output (I2C)", "3.90",
     {"sensor": "light", "interface": "I2C", "range_lux": "0..65535"}, ["light", "lux", "ambient", "i2c"]),
    ("VLT-SEN-LDR-P10", "Photoresistor (LDR) 5 mm — pack of 10", "1.90",
     {"sensor": "light", "pack_size": 10}, ["light", "ldr", "photoresistor", "pack-of-10"]),
    ("VLT-SEN-PIR", "PIR motion sensor module, adjustable delay", "2.90",
     {"sensor": "motion", "range_m": 7}, ["motion", "pir", "presence", "infrared"]),
    ("VLT-SEN-SOIL-CAP", "Capacitive soil moisture sensor (corrosion resistant)", "3.40",
     {"sensor": "soil moisture", "output": "analog"}, ["soil", "moisture", "capacitive", "garden", "plant"]),
    ("VLT-SEN-GAS-MQ", "Gas sensor module (LPG, smoke, alcohol)", "3.90",
     {"sensor": "gas", "output": "analog+digital"}, ["gas", "smoke", "lpg", "alcohol", "air-quality"]),
    ("VLT-SEN-HALL-P5", "Hall effect sensor, digital, TO-92 — pack of 5", "2.40",
     {"sensor": "magnetic", "pack_size": 5}, ["hall", "magnetic", "pack-of-5"]),
    ("VLT-SEN-CUR-5A", "Current sensor module ±5 A (Hall)", "4.90",
     {"sensor": "current", "range_a": 5}, ["current", "ammeter", "hall", "5a"]),
    ("VLT-SEN-CUR-20A", "Current sensor module ±20 A (Hall)", "5.40",
     {"sensor": "current", "range_a": 20}, ["current", "ammeter", "hall", "20a"]),
    ("VLT-SEN-CUR-30A", "Current sensor module ±30 A (Hall)", "5.90",
     {"sensor": "current", "range_a": 30}, ["current", "ammeter", "hall", "30a"]),
    ("VLT-SEN-LOAD-1KG", "Load cell 1 kg with 24-bit amplifier board", "6.90",
     {"sensor": "weight", "capacity_kg": 1}, ["load-cell", "weight", "scale", "1kg"]),
    ("VLT-SEN-LOAD-5KG", "Load cell 5 kg with 24-bit amplifier board", "7.40",
     {"sensor": "weight", "capacity_kg": 5}, ["load-cell", "weight", "scale", "5kg"]),
    ("VLT-SEN-LOAD-20KG", "Load cell 20 kg with 24-bit amplifier board", "8.90",
     {"sensor": "weight", "capacity_kg": 20}, ["load-cell", "weight", "scale", "20kg"]),
    ("VLT-SEN-COLOUR", "RGB colour sensor with IR filter (I2C)", "6.90",
     {"sensor": "colour", "interface": "I2C"}, ["colour", "color", "rgb", "i2c"]),
    ("VLT-SEN-UV", "UV index sensor (I2C)", "5.90",
     {"sensor": "uv", "interface": "I2C"}, ["uv", "ultraviolet", "uv-index", "i2c"]),
    ("VLT-SEN-TC-K", "Thermocouple amplifier with K-type probe (0-1024 °C)", "12.90",
     {"sensor": "temperature", "range_c": "0..1024", "interface": "SPI"},
     ["temperature", "thermocouple", "k-type", "high-temperature"]),
    ("VLT-SEN-MIC", "Electret microphone module with amplifier", "3.90",
     {"sensor": "sound", "output": "analog"}, ["microphone", "sound", "audio", "mic"]),
)

DISPLAYS = (
    ("VLT-DSP-OLED096-WHT", "OLED display 0.96 in 128x64 I2C, white", "5.90",
     {"size_in": 0.96, "resolution": "128x64", "interface": "I2C", "colour": "white"}, ["oled", "0.96", "128x64"]),
    ("VLT-DSP-OLED096-BLU", "OLED display 0.96 in 128x64 I2C, blue", "5.90",
     {"size_in": 0.96, "resolution": "128x64", "interface": "I2C", "colour": "blue"}, ["oled", "0.96", "128x64"]),
    ("VLT-DSP-OLED130-WHT", "OLED display 1.3 in 128x64 I2C, white", "8.90",
     {"size_in": 1.3, "resolution": "128x64", "interface": "I2C", "colour": "white"}, ["oled", "1.3", "128x64"]),
    ("VLT-DSP-LCD1602-BLU", "LCD 16x2 character display with I2C backpack, blue", "4.90",
     {"resolution": "16x2", "interface": "I2C", "colour": "blue"}, ["lcd", "16x2", "character", "1602"]),
    ("VLT-DSP-LCD1602-GRN", "LCD 16x2 character display with I2C backpack, yellow-green", "4.90",
     {"resolution": "16x2", "interface": "I2C", "colour": "yellow-green"}, ["lcd", "16x2", "character", "1602"]),
    ("VLT-DSP-TFT24-TOUCH", "TFT display 2.4 in 320x240 with resistive touch (SPI)", "12.90",
     {"size_in": 2.4, "resolution": "320x240", "interface": "SPI", "touch": True}, ["tft", "touch", "colour", "lcd"]),
    ("VLT-DSP-EPAPER29", "E-paper display 2.9 in 296x128, black/white (SPI)", "17.90",
     {"size_in": 2.9, "resolution": "296x128", "interface": "SPI"}, ["e-paper", "e-ink", "epaper", "low-power"]),
)

MOTORS = (
    ("VLT-MOT-SERVO9G-P2", "Micro servo 9 g, 180° — pack of 2", "5.90", {"type": "servo", "pack_size": 2,
                                                                          "torque_kgcm": 1.8},
     ["servo", "micro-servo", "9g", "rc", "pack-of-2"]),
    ("VLT-MOT-SERVO20KG", "Metal-gear servo 20 kg·cm, 270°", "12.90", {"type": "servo", "torque_kgcm": 20},
     ["servo", "metal-gear", "high-torque", "robotics"]),
    ("VLT-MOT-STEP42-15A", "Stepper motor 42 mm (size 17) 1.5 A, 1.8°", "13.90",
     {"type": "stepper", "frame_mm": 42, "current_a": 1.5, "step_deg": 1.8}, ["stepper", "nema17", "size-17",
                                                                              "3d-printer", "cnc"]),
    ("VLT-MOT-STEPDRV-P5", "Stepper motor driver module, microstepping — pack of 5", "9.90",
     {"type": "stepper driver", "pack_size": 5, "current_a": 2.0}, ["stepper-driver", "driver", "cnc",
                                                                    "3d-printer", "pack-of-5"]),
    ("VLT-MOT-GEAR6V-P2", "DC gear motor 6 V 200 rpm with wheel — pack of 2", "5.90",
     {"type": "dc gear motor", "voltage_v": 6, "rpm": 200, "pack_size": 2}, ["dc-motor", "gear-motor",
                                                                             "robot", "pack-of-2"]),
    ("VLT-MOT-HBRIDGE-2A", "Dual H-bridge DC motor driver 2 A", "4.90",
     {"type": "motor driver", "channels": 2, "current_a": 2.0}, ["motor-driver", "h-bridge", "dc-motor"]),
    ("VLT-MOT-VIBE-P5", "Coin vibration motor 3 V — pack of 5", "3.90",
     {"type": "vibration", "voltage_v": 3, "pack_size": 5}, ["vibration", "haptic", "coin-motor", "pack-of-5"]),
    ("VLT-MOT-STEP5V-DRV", "Geared stepper motor 5 V with driver board", "3.90",
     {"type": "stepper", "voltage_v": 5}, ["stepper", "geared", "5v", "driver"]),
)


def _table(b: _Builder, rows: tuple, category: str, family_prefix: str, stock: tuple[int, int],
           extra_tags: list[str], describe, brand: str = "Voltline") -> None:
    for sku, name, price, attrs, tags in rows:
        b.add(sku, name, category, price, description=describe(name, attrs), tags=[*tags, *extra_tags],
              attributes=dict(attrs), family=family_prefix, stock=stock, brand=brand)


def _boards_sensors(b: _Builder) -> None:
    _table(b, DEV_BOARDS, "dev-boards", "VLT-DEV-NOVA", (60, 900), ["dev-board", "development-board", "maker"],
           lambda n, a: (f"{n}. Programmable over USB with the open toolchains; pinout card and quick-start guide "
                         "in the box."))
    _table(b, SENSORS, "sensors", "VLT-SEN", (80, 1500), ["sensor", "module", "maker"],
           lambda n, a: f"{n}. Breakout board with 2.54 mm headers, works at 3.3 V and 5 V logic.")
    _table(b, DISPLAYS, "displays", "VLT-DSP", (60, 800), ["display", "screen", "module"],
           lambda n, a: f"{n}. Ready-to-use module with mounting holes and 2.54 mm header.")
    _table(b, MOTORS, "motors", "VLT-MOT", (60, 800), ["motor", "robotics", "maker"],
           lambda n, a: f"{n}. For robotics, automation and maker projects.")


# --------------------------------------------------------------------------- interconnect

CONNECTORS = (
    ("VLT-CON-HDR-M140-254-P10", "Pin header male 1x40 2.54 mm straight — pack of 10", "2.40",
     {"pitch_mm": 2.54, "pins": 40, "gender": "male", "pack_size": 10}, ["pin-header", "header", "male", "2.54mm"]),
    ("VLT-CON-HDR-M140-254RA-P10", "Pin header male 1x40 2.54 mm right-angle — pack of 10", "2.90",
     {"pitch_mm": 2.54, "pins": 40, "gender": "male", "pack_size": 10, "angle": "right"},
     ["pin-header", "header", "male", "right-angle", "2.54mm"]),
    ("VLT-CON-HDR-F140-254-P10", "Pin header female 1x40 2.54 mm — pack of 10", "3.90",
     {"pitch_mm": 2.54, "pins": 40, "gender": "female", "pack_size": 10},
     ["pin-header", "header", "female", "socket", "2.54mm"]),
    ("VLT-CON-HDR-M240-254-P5", "Pin header male 2x40 2.54 mm straight — pack of 5", "2.90",
     {"pitch_mm": 2.54, "pins": 80, "gender": "male", "pack_size": 5}, ["pin-header", "header", "male", "dual-row"]),
    ("VLT-CON-HDR-F220-254-P5", "Pin header female 2x20 2.54 mm — pack of 5", "3.40",
     {"pitch_mm": 2.54, "pins": 40, "gender": "female", "pack_size": 5},
     ["pin-header", "header", "female", "dual-row", "2x20"]),
    ("VLT-CON-HDR-M140-200-P10", "Pin header male 1x40 2.0 mm straight — pack of 10", "2.90",
     {"pitch_mm": 2.0, "pins": 40, "gender": "male", "pack_size": 10}, ["pin-header", "header", "male", "2.0mm"]),
    ("VLT-CON-HDR-M150-127-P5", "Pin header male 1x50 1.27 mm straight — pack of 5", "2.90",
     {"pitch_mm": 1.27, "pins": 50, "gender": "male", "pack_size": 5}, ["pin-header", "header", "male", "1.27mm"]),
    ("VLT-CON-DIP8-P10", "IC socket DIP-8 — pack of 10", "1.40", {"pins": 8, "pack_size": 10},
     ["ic-socket", "dip", "dip-8", "socket"]),
    ("VLT-CON-DIP14-P10", "IC socket DIP-14 — pack of 10", "1.60", {"pins": 14, "pack_size": 10},
     ["ic-socket", "dip", "dip-14", "socket"]),
    ("VLT-CON-DIP16-P10", "IC socket DIP-16 — pack of 10", "1.70", {"pins": 16, "pack_size": 10},
     ["ic-socket", "dip", "dip-16", "socket"]),
    ("VLT-CON-DIP28-P10", "IC socket DIP-28 narrow — pack of 10", "2.40", {"pins": 28, "pack_size": 10},
     ["ic-socket", "dip", "dip-28", "socket"]),
    ("VLT-CON-TERM2-508-P10", "PCB screw terminal 2-pin 5.08 mm — pack of 10", "2.90",
     {"pitch_mm": 5.08, "pins": 2, "pack_size": 10}, ["screw-terminal", "terminal-block", "2-pin"]),
    ("VLT-CON-TERM3-508-P10", "PCB screw terminal 3-pin 5.08 mm — pack of 10", "3.40",
     {"pitch_mm": 5.08, "pins": 3, "pack_size": 10}, ["screw-terminal", "terminal-block", "3-pin"]),
    ("VLT-CON-PLUG4-381-P5", "Pluggable terminal block 4-pin 3.81 mm — pack of 5", "3.90",
     {"pitch_mm": 3.81, "pins": 4, "pack_size": 5}, ["terminal-block", "pluggable", "4-pin"]),
    ("VLT-CON-DCJACK-2155-P5", "DC barrel jack 5.5 x 2.1 mm panel mount — pack of 5", "3.40",
     {"barrel": "5.5x2.1", "pack_size": 5}, ["dc-jack", "barrel-jack", "power", "5.5x2.1"]),
    ("VLT-CON-DCPLUG-2155-P5", "DC barrel plug 5.5 x 2.1 mm with 30 cm lead — pack of 5", "3.90",
     {"barrel": "5.5x2.1", "pack_size": 5, "length_m": 0.3}, ["dc-plug", "barrel-plug", "power", "pigtail"]),
    ("VLT-CON-CRIMP254-KIT", "2.54 mm crimp housing and terminal kit (620 pcs)", "9.90",
     {"pitch_mm": 2.54, "pieces": 620}, ["crimp", "connector-kit", "housing", "2.54mm", "kit"]),
    ("VLT-CON-WTB250-KIT", "2.5 mm wire-to-board connector kit 2-6 pin (230 pcs)", "8.90",
     {"pitch_mm": 2.5, "pieces": 230}, ["wire-to-board", "connector-kit", "2.5mm", "kit"]),
    ("VLT-CON-USBC-BRK-P2", "USB-C receptacle breakout board — pack of 2", "3.90",
     {"connector": "USB-C", "pack_size": 2}, ["usb-c", "breakout", "type-c"]),
    ("VLT-CON-USBC-16P-P5", "USB-C 16-pin receptacle, SMD — pack of 5", "2.90",
     {"connector": "USB-C", "pins": 16, "pack_size": 5}, ["usb-c", "receptacle", "type-c", "smd"]),
    ("VLT-CON-IDC10-1M", "Grey ribbon cable 10-way 1.27 mm — 1 m", "2.40",
     {"ways": 10, "length_m": 1.0}, ["ribbon-cable", "idc", "flat-cable"]),
    ("VLT-CON-IDC2X5-P10", "IDC socket 2x5 2.54 mm — pack of 10", "2.40",
     {"pins": 10, "pack_size": 10}, ["idc", "ribbon", "socket", "2x5"]),
    ("VLT-CON-SPADE-KIT", "Insulated spade and ring terminal kit (300 pcs)", "6.90",
     {"pieces": 300}, ["spade-terminal", "ring-terminal", "crimp", "kit"]),
    ("VLT-CON-BANANA4-P10", "4 mm banana socket, panel mount, red/black — pack of 10", "4.90",
     {"diameter_mm": 4, "pack_size": 10}, ["banana-socket", "binding-post", "4mm", "test"]),
)


def _interconnect(b: _Builder) -> None:
    _table(b, CONNECTORS, "connectors", "VLT-CON", (150, 2500), ["connector", "connectors"],
           lambda n, a: f"{n}. Tinned contacts, for prototyping and PCB assembly.")
    for ends, ends_label in (("MM", "male-male"), ("MF", "male-female"), ("FF", "female-female")):
        for cm, price in ((10, "2.40"), (20, "2.90"), (30, "3.40")):
            b.add(f"VLT-JMP-{ends}-{cm}CM-40", f"Jumper wires {ends_label} {cm} cm — 40 pcs", "jumper-wires", price,
                  description=(f"40 colour-coded {ends_label} jumper wires, {cm} cm, 2.54 mm pitch, peel-apart "
                               "ribbon."),
                  tags=["jumper-wires", "jumper", "dupont-style", "breadboard", ends_label, f"{cm}cm", "wires"],
                  attributes={"ends": ends_label, "length_cm": cm, "count": 40, "pitch_mm": 2.54},
                  family="VLT-JMP", stock=(200, 2500))
    for count, price in ((140, "4.90"), (350, "8.90")):
        b.add(f"VLT-JMP-KIT-{count}", f"Pre-cut breadboard jumper wire kit — {count} pcs", "jumper-wires", price,
              description=f"{count} pre-formed solid-core jumper wires in 14 lengths, in a sorting box.",
              tags=["jumper-wires", "jumper", "kit", "breadboard", "solid-core", "wires"],
              attributes={"count": count, "lengths": 14}, family="VLT-JMP", stock=(100, 1200))
    for points, colour, price in ((170, "white", "1.90"), (400, "white", "2.90"), (400, "transparent", "3.40"),
                                  (830, "white", "4.90"), (830, "transparent", "5.40"), (3220, "white", "19.90")):
        b.add(f"VLT-BB-{points}-{colour[:3].upper()}", f"Solderless breadboard {points} tie-points, {colour}",
              "breadboards", price,
              description=(f"Solderless breadboard with {points} tie-points, {colour}, self-adhesive base and "
                           "power rails."),
              tags=["breadboard", "solderless", "prototyping", f"{points}", colour],
              attributes={"tie_points": points, "colour": colour}, family="VLT-BB", stock=(100, 2000))
    b.add("VLT-BB-PSU-MODULE", "Breadboard power supply module 3.3 V / 5 V", "breadboards", "2.90",
          description="Plug-in breadboard power module with selectable 3.3 V and 5 V rails, USB and barrel input.",
          tags=["breadboard", "power-supply", "3.3v", "5v", "module"],
          attributes={"output_v": "3.3/5", "input": "USB / 6.5-12 V"}, family="VLT-BB", stock=(100, 1500))
    b.add("VLT-BB-KIT-830", "Breadboard starter kit: 830 board, 65 jumpers, power module", "breadboards", "8.90",
          description="830-point breadboard with 65 jumper wires and a 3.3/5 V power module, in a box.",
          tags=["breadboard", "kit", "starter-kit", "jumper-wires", "830"],
          attributes={"tie_points": 830, "jumpers": 65}, family="VLT-BB", stock=(80, 900))
    for colour in ("red", "black", "blue", "green", "yellow", "white"):
        b.add(f"VLT-WIRE-22AWG-SOL-{colour[:3].upper()}-10M", f"Hook-up wire 22 AWG solid core, {colour} — 10 m",
              "wire", "2.90",
              description=f"22 AWG (0.33 mm2) solid tinned-copper hook-up wire, PVC insulation, {colour}, 10 m spool.",
              tags=["wire", "hook-up-wire", "22awg", "solid-core", colour, "10m"],
              attributes={"awg": 22, "core": "solid", "colour": colour, "length_m": 10.0}, family="VLT-WIRE",
              stock=(100, 1500))
    for awg, price in ((22, "4.90"), (26, "3.90")):
        for colour in ("red", "black"):
            b.add(f"VLT-WIRE-{awg}AWG-SIL-{colour[:3].upper()}-10M",
                  f"Silicone wire {awg} AWG stranded, {colour} — 10 m", "wire", price,
                  description=(f"Flexible {awg} AWG stranded tinned-copper wire with heat-resistant silicone "
                               f"insulation, {colour}, 10 m."),
                  tags=["wire", "silicone-wire", f"{awg}awg", "stranded", "flexible", colour, "10m"],
                  attributes={"awg": awg, "core": "stranded", "colour": colour, "length_m": 10.0},
                  family="VLT-WIRE", stock=(100, 1200))
    b.add("VLT-WIRE-HEATSHRINK-328", "Heat-shrink tubing assortment 2:1 (328 pcs)", "wire", "6.90",
          description="328 pieces of 2:1 heat-shrink tubing in 8 diameters and 5 colours, in a sorting box.",
          tags=["heat-shrink", "tubing", "insulation", "assortment", "wire"],
          attributes={"pieces": 328, "ratio": "2:1"}, family="VLT-WIRE", stock=(100, 1200))
    b.add("VLT-WIRE-22AWG-SOL-KIT6", "Hook-up wire kit 22 AWG solid, 6 colours x 10 m", "wire", "14.90",
          description="Six 10 m spools of 22 AWG solid hook-up wire in a dispenser box.",
          tags=["wire", "hook-up-wire", "22awg", "solid-core", "kit"],
          attributes={"awg": 22, "core": "solid", "length_m": 60.0}, family="VLT-WIRE", stock=(80, 900))


USB_CABLES = (
    # code, title, power_w, a-end, b-end, base price
    ("C2C-60W", "USB-C to USB-C cable 60W (3A)", 60, "USB-C", "USB-C", "3.90"),
    ("C2C-100W", "USB-C to USB-C cable 100W (5A)", 100, "USB-C", "USB-C", "5.90"),
    ("A2C", "USB-A to USB-C cable 3A", 15, "USB-A", "USB-C", "2.90"),
    ("C2MB", "USB-C to Micro-B cable 2A", 10, "USB-C", "Micro-B", "2.40"),
)
CABLE_LENGTHS = (("0M3", 0.3, "0.00"), ("1M", 1.0, "2.00"), ("2M", 2.0, "3.00"), ("3M", 3.0, "4.00"))


def _cables(b: _Builder) -> None:
    for code, title, watts, end_a, end_b, base in USB_CABLES:
        for lcode, metres, add in CABLE_LENGTHS:
            length = f"{_num(metres)} m"
            b.add(f"VLT-CBL-{code}-{lcode}", f"{title} braided — {length}", "cables",
                  _money(Decimal(base) + Decimal(add)),
                  description=(f"Braided {end_a} to {end_b} charge and data cable, {watts} W, USB 2.0 data "
                               f"(480 Mbps), {length}."),
                  tags=["cable", "usb", "usb-cable", end_a.lower(), end_b.lower(), "type-c", "charging",
                        f"{watts}w", f"{_num(metres)}m", "braided"],
                  attributes={"connector_a": end_a, "connector_b": end_b, "power_w": watts, "length_m": metres,
                              "data": "USB 2.0"},
                  family=f"VLT-CBL-{code}", stock=(100, 1500))


# --------------------------------------------------------------------------- power, lighting, tools

POWER_SUPPLIES = (
    ("VLT-PSU-BENCH-30V5A", "Bench DC power supply 0-30 V 0-5 A", "69.90",
     {"output_v": "0-30", "output_a": 5, "type": "bench"}, ["bench-power-supply", "lab", "adjustable"]),
    ("VLT-PSU-BENCH-30V10A", "Bench DC power supply 0-30 V 0-10 A", "119.00",
     {"output_v": "0-30", "output_a": 10, "type": "bench"}, ["bench-power-supply", "lab", "adjustable"]),
    ("VLT-PSU-BENCH-60V5A-P", "Programmable bench power supply 0-60 V 0-5 A (USB)", "149.00",
     {"output_v": "0-60", "output_a": 5, "type": "bench", "programmable": True},
     ["bench-power-supply", "lab", "programmable"]),
    ("VLT-PSU-USBC-5V2A", "USB-C wall adapter 5 V 2 A (10 W)", "6.90",
     {"output_v": 5, "output_a": 2, "output_w": 10, "connector": "USB-C"}, ["wall-adapter", "usb-c", "5v"]),
    ("VLT-PSU-USBC-5V3A", "USB-C wall adapter 5 V 3 A (15 W)", "8.90",
     {"output_v": 5, "output_a": 3, "output_w": 15, "connector": "USB-C"}, ["wall-adapter", "usb-c", "5v"]),
    ("VLT-PSU-DC-9V1A", "Wall adapter 9 V 1 A, 5.5 x 2.1 mm barrel", "7.90",
     {"output_v": 9, "output_a": 1, "connector": "5.5x2.1"}, ["wall-adapter", "barrel", "9v"]),
    ("VLT-PSU-DC-12V2A", "Wall adapter 12 V 2 A, 5.5 x 2.1 mm barrel", "9.90",
     {"output_v": 12, "output_a": 2, "connector": "5.5x2.1"}, ["wall-adapter", "barrel", "12v"]),
    ("VLT-PSU-DC-12V5A", "Desktop power supply 12 V 5 A, 5.5 x 2.1 mm barrel", "16.90",
     {"output_v": 12, "output_a": 5, "connector": "5.5x2.1"}, ["desktop-power-supply", "barrel", "12v", "led-strip"]),
    ("VLT-PSU-DC-24V2A", "Desktop power supply 24 V 2 A, 5.5 x 2.5 mm barrel", "17.90",
     {"output_v": 24, "output_a": 2, "connector": "5.5x2.5"}, ["desktop-power-supply", "barrel", "24v"]),
    ("VLT-PSU-PD-30W", "USB-C PD charger 30 W", "19.90",
     {"output_w": 30, "usb_pd": True, "ports": "1x USB-C"}, ["charger", "usb-c", "usb-pd", "30w"]),
    ("VLT-PSU-PD-65W", "USB-C PD charger 65 W, 2 ports", "34.90",
     {"output_w": 65, "usb_pd": True, "ports": "2x USB-C"}, ["charger", "usb-c", "usb-pd", "65w", "laptop"]),
    ("VLT-PSU-PD-100W", "USB-C PD charger 100 W GaN, 3 ports", "49.90",
     {"output_w": 100, "usb_pd": True, "ports": "2x USB-C, 1x USB-A", "gan": True},
     ["charger", "usb-c", "usb-pd", "100w", "gan", "laptop"]),
    ("VLT-PSU-DIN-24V60W", "DIN-rail power supply 24 V 2.5 A (60 W)", "29.90",
     {"output_v": 24, "output_a": 2.5, "output_w": 60, "mounting": "DIN rail"}, ["din-rail", "24v", "industrial"]),
    ("VLT-PSU-BUCK3A-P2", "Adjustable buck converter module 3 A — pack of 2", "4.90",
     {"input_v": "4.5-28", "output_v": "0.8-20", "output_a": 3, "pack_size": 2},
     ["buck-converter", "step-down", "dc-dc", "module"]),
    ("VLT-PSU-BOOST2A-P2", "Adjustable boost converter module 2 A — pack of 2", "4.90",
     {"input_v": "2-24", "output_v": "5-28", "output_a": 2, "pack_size": 2},
     ["boost-converter", "step-up", "dc-dc", "module"]),
    ("VLT-PSU-LIPOCHG-P5", "Single-cell LiPo charger module USB-C 1 A — pack of 5", "4.40",
     {"charge_a": 1, "usb_c": True, "pack_size": 5}, ["lipo-charger", "charger", "usb-c", "li-ion", "module"]),
)

POWER_BANKS = (
    ("VLT-PB-5000-MINI", "Voltline 5000 mAh mini power bank USB-C", "17.90",
     {"capacity_mah": 5000, "output_w": 12, "usb_c": True, "usb_pd": False, "ports": "1x USB-C", "energy_wh": 18.5,
      "weight_g": 110}, ["5000mah", "5000", "mini"]),
    ("VLT-PB-10000-PD20", "Voltline 10000 mAh USB-C PD power bank 20 W", "24.90",
     {"capacity_mah": 10000, "output_w": 20, "usb_c": True, "usb_pd": True, "ports": "1x USB-C PD, 1x USB-A",
      "energy_wh": 37, "weight_g": 205}, ["10000mah", "10000", "usb-pd", "20w"]),
    ("VLT-PB-20000-PD45", "Voltline 20000 mAh USB-C PD power bank 45 W", "44.90",
     {"capacity_mah": 20000, "output_w": 45, "usb_c": True, "usb_pd": True, "ports": "2x USB-C PD, 1x USB-A",
      "energy_wh": 74, "weight_g": 395}, ["20000mah", "20000", "usb-pd", "45w", "laptop"]),
    ("VLT-PB-20000-PD65", "Voltline 20000 mAh USB-C PD laptop power bank 65 W", "59.90",
     {"capacity_mah": 20000, "output_w": 65, "usb_c": True, "usb_pd": True, "ports": "2x USB-C PD, 1x USB-A",
      "energy_wh": 74, "weight_g": 430}, ["20000mah", "20000", "usb-pd", "65w", "laptop"]),
    ("VLT-PB-26800-PD100", "Voltline 26800 mAh USB-C PD power bank 100 W (99 Wh)", "84.90",
     {"capacity_mah": 26800, "output_w": 100, "usb_c": True, "usb_pd": True, "ports": "2x USB-C PD, 1x USB-A",
      "energy_wh": 99, "weight_g": 560}, ["26800mah", "26800", "usb-pd", "100w", "laptop"]),
)

HEADLAMPS = (
    ("VLT-HL-STW-H400", "Strahlwerk H400 headlamp 400 lm (3x AAA)", "32.90",
     {"lumens": 400, "beam_distance_m": 85, "battery": "3 x AAA", "rechargeable": False, "water_rating": "IPX4",
      "weight_g": 82}, ["400-lumen", "aaa", "red-light"]),
    ("VLT-HL-STW-H900R", "Strahlwerk H900R rechargeable headlamp 900 lm (USB-C)", "64.90",
     {"lumens": 900, "beam_distance_m": 130, "battery": "2200 mAh Li-ion", "capacity_mah": 2200,
      "rechargeable": True, "usb_c": True, "water_rating": "IPX6", "weight_g": 112},
     ["900-lumen", "rechargeable", "usb-c"]),
    ("VLT-HL-STW-H1200R", "Strahlwerk H1200R rechargeable headlamp 1200 lm (18650, USB-C)", "69.90",
     {"lumens": 1200, "beam_distance_m": 180, "battery": "3000 mAh 18650", "capacity_mah": 3000,
      "rechargeable": True, "usb_c": True, "water_rating": "IPX6", "weight_g": 140},
     ["1200-lumen", "rechargeable", "usb-c", "18650"]),
    ("VLT-HL-STW-COB250", "Strahlwerk COB250 wide-beam work headlamp 250 lm (USB-C)", "14.90",
     {"lumens": 250, "beam_distance_m": 30, "battery": "1200 mAh Li-ion", "capacity_mah": 1200,
      "rechargeable": True, "usb_c": True, "water_rating": "IPX4", "weight_g": 58},
     ["250-lumen", "cob", "work-light", "rechargeable", "usb-c"]),
)

FLASHLIGHTS = (
    ("VLT-FL-STW-F1000R", "Strahlwerk F1000R rechargeable flashlight 1000 lm (USB-C)", "39.90",
     {"lumens": 1000, "beam_distance_m": 200, "battery": "18650", "rechargeable": True, "usb_c": True},
     ["1000-lumen", "rechargeable", "usb-c", "18650"]),
    ("VLT-FL-STW-F3000R", "Strahlwerk F3000R rechargeable flashlight 3000 lm (21700)", "79.90",
     {"lumens": 3000, "beam_distance_m": 350, "battery": "21700", "rechargeable": True, "usb_c": True},
     ["3000-lumen", "rechargeable", "usb-c", "21700"]),
    ("VLT-FL-STW-P150", "Strahlwerk P150 inspection penlight 150 lm (AAA)", "17.90",
     {"lumens": 150, "beam_distance_m": 40, "battery": "2 x AAA", "rechargeable": False},
     ["150-lumen", "penlight", "inspection", "aaa"]),
    ("VLT-FL-STW-WORK1000", "Strahlwerk W1000 magnetic COB work light 1000 lm (USB-C)", "27.90",
     {"lumens": 1000, "battery": "4000 mAh Li-ion", "capacity_mah": 4000, "rechargeable": True, "usb_c": True,
      "magnetic": True}, ["1000-lumen", "work-light", "cob", "magnetic", "rechargeable"]),
)

MULTITOOLS = (
    ("VLT-MT-ZW15", "Zangwerk 15-in-1 multitool", "49.90",
     {"tools_count": 15, "blade_length_mm": 68, "material": "stainless steel", "locking_blade": True,
      "weight_g": 210}, ["15-in-1", "pliers", "knife", "wire-cutter"]),
    ("VLT-MT-ZW9", "Zangwerk Pocket 9-in-1 multitool", "27.90",
     {"tools_count": 9, "blade_length_mm": 45, "material": "stainless steel", "locking_blade": False,
      "weight_g": 105}, ["9-in-1", "pocket", "keychain", "pliers"]),
    ("VLT-MT-ZWEL12", "Zangwerk electrician's multitool 12-in-1 (stripper, crimper)", "44.90",
     {"tools_count": 12, "material": "stainless steel", "wire_stripper_awg": "10-22", "weight_g": 230},
     ["12-in-1", "electrician", "wire-stripper", "crimper", "pliers"]),
    ("VLT-MT-ZW18BIT", "Zangwerk 18-in-1 multitool with bit driver", "74.90",
     {"tools_count": 18, "blade_length_mm": 72, "material": "stainless steel", "locking_blade": True,
      "weight_g": 255}, ["18-in-1", "bit-driver", "pliers", "knife", "heavy-duty"]),
)

SOLDERING = (
    ("VLT-SLD-LW-IRON60", "Loetwerk 60 W adjustable soldering iron (200-450 °C)", "19.90",
     {"power_w": 60, "temp_range_c": "200-450"}, ["soldering-iron", "iron", "adjustable", "60w"]),
    ("VLT-SLD-LW-T65USBC", "Loetwerk T65 USB-C PD soldering iron 65 W", "49.90",
     {"power_w": 65, "usb_c": True, "temp_range_c": "100-400"}, ["soldering-iron", "usb-c", "portable", "65w"]),
    ("VLT-SLD-LW-ST80", "Loetwerk ST80 digital soldering station 80 W", "79.90",
     {"power_w": 80, "temp_range_c": "150-480", "display": "digital"}, ["soldering-station", "station", "80w"]),
    ("VLT-SLD-LW-HA700", "Loetwerk HA700 hot-air rework station 700 W", "99.00",
     {"power_w": 700, "temp_range_c": "100-500"}, ["hot-air", "rework-station", "smd"]),
    ("VLT-SLD-SAC305-08-100G", "Lead-free solder wire SAC305 0.8 mm — 100 g", "12.90",
     {"alloy": "SAC305", "diameter_mm": 0.8, "weight_g": 100, "flux_core": True},
     ["solder", "lead-free", "solder-wire", "0.8mm", "sac305"]),
    ("VLT-SLD-SAC305-08-250G", "Lead-free solder wire SAC305 0.8 mm — 250 g", "26.90",
     {"alloy": "SAC305", "diameter_mm": 0.8, "weight_g": 250, "flux_core": True},
     ["solder", "lead-free", "solder-wire", "0.8mm", "sac305"]),
    ("VLT-SLD-SAC305-10-250G", "Lead-free solder wire SAC305 1.0 mm — 250 g", "25.90",
     {"alloy": "SAC305", "diameter_mm": 1.0, "weight_g": 250, "flux_core": True},
     ["solder", "lead-free", "solder-wire", "1.0mm", "sac305"]),
    ("VLT-SLD-SAC305-05-50G", "Lead-free solder wire SAC305 0.5 mm — 50 g", "8.90",
     {"alloy": "SAC305", "diameter_mm": 0.5, "weight_g": 50, "flux_core": True},
     ["solder", "lead-free", "solder-wire", "0.5mm", "smd", "sac305"]),
    ("VLT-SLD-FLUXPEN", "No-clean flux pen 10 ml", "5.90", {"volume_ml": 10}, ["flux", "flux-pen", "no-clean"]),
    ("VLT-SLD-FLUXPASTE", "No-clean flux paste 10 ml syringe", "6.90", {"volume_ml": 10},
     ["flux", "flux-paste", "no-clean", "smd"]),
    ("VLT-SLD-WICK-15", "Desoldering braid 1.5 mm — 1.5 m", "3.40", {"width_mm": 1.5, "length_m": 1.5},
     ["desoldering", "braid", "wick", "solder-wick"]),
    ("VLT-SLD-WICK-25", "Desoldering braid 2.5 mm — 1.5 m", "3.90", {"width_mm": 2.5, "length_m": 1.5},
     ["desoldering", "braid", "wick", "solder-wick"]),
    ("VLT-SLD-PUMP", "Desoldering pump, anti-static", "6.90", {"esd_safe": True},
     ["desoldering", "solder-sucker", "pump"]),
    ("VLT-SLD-LW-TIPS5", "Loetwerk replacement tip set for ST80 (5 tips)", "14.90", {"pieces": 5},
     ["soldering-tips", "tips", "replacement"]),
    ("VLT-SLD-HELPHANDS", "Helping hands with magnifier and 4 flexible arms", "12.90", {"arms": 4,
                                                                                         "magnifier": True},
     ["helping-hands", "third-hand", "magnifier"]),
    ("VLT-SLD-TIPCLEAN", "Brass tip cleaner with stand", "5.90", {"material": "brass wool"},
     ["tip-cleaner", "brass-wool", "cleaning"]),
)

HAND_TOOLS = (
    ("VLT-HT-ZW-FLUSH125", "Zangwerk flush cutters 125 mm", "8.90", {"length_mm": 125},
     ["flush-cutters", "side-cutters", "cutters", "pliers"]),
    ("VLT-HT-ZW-NEEDLE150", "Zangwerk needle-nose pliers 150 mm", "9.90", {"length_mm": 150},
     ["needle-nose-pliers", "pliers"]),
    ("VLT-HT-ZW-STRIPAUTO", "Zangwerk automatic wire stripper 0.2-6 mm2", "14.90", {"range_mm2": "0.2-6"},
     ["wire-stripper", "stripper", "automatic"]),
    ("VLT-HT-ZW-SCREW24", "Zangwerk precision screwdriver set, 24 bits", "12.90", {"bits": 24},
     ["screwdriver", "precision", "bits", "electronics"]),
    ("VLT-HT-ZW-SCREW64", "Zangwerk precision screwdriver set, 64 bits", "24.90", {"bits": 64},
     ["screwdriver", "precision", "bits", "repair"]),
    ("VLT-HT-ZW-TWEEZ6", "Zangwerk ESD-safe tweezers set (6 pcs)", "8.90", {"pieces": 6, "esd_safe": True},
     ["tweezers", "esd", "smd"]),
    ("VLT-HT-ZW-CRIMP254", "Zangwerk ratchet crimping tool for 2.54 mm terminals", "24.90",
     {"terminals": "2.54 mm"}, ["crimping-tool", "crimper", "2.54mm"]),
    ("VLT-HT-ZW-FERRULE", "Zangwerk ferrule crimp tool with 1200 ferrules", "29.90", {"ferrules": 1200},
     ["crimping-tool", "ferrule", "crimper", "kit"]),
    ("VLT-HT-ZW-HEX9", "Zangwerk hex key set metric (9 pcs)", "9.90", {"pieces": 9},
     ["hex-key", "allen-key", "metric"]),
    ("VLT-HT-CALIPER150", "Digital caliper 150 mm, stainless steel", "19.90", {"range_mm": 150, "resolution_mm": 0.01},
     ["caliper", "measuring", "digital"]),
    ("VLT-HT-CUTMAT-A4", "Self-healing cutting mat A4", "9.90", {"size": "A4"}, ["cutting-mat", "workbench"]),
    ("VLT-HT-HEATGUN2000", "Heat gun 2000 W with 4 nozzles", "34.90", {"power_w": 2000},
     ["heat-gun", "heat-shrink", "hot-air"]),
    ("VLT-HT-PCBVISE", "PCB holder vise, 360° rotating", "21.90", {"rotation_deg": 360, "max_board_mm": 200},
     ["pcb-holder", "vise", "workbench"]),
    ("VLT-HT-ZW-KNIFE", "Zangwerk precision utility knife with 10 blades", "5.90", {"blades": 10},
     ["knife", "utility-knife", "hobby-knife"]),
)

TEST_EQUIPMENT = (
    ("VLT-TST-MG-DMM100", "Messgrad DMM100 digital multimeter (basic)", "14.90",
     {"counts": 2000, "true_rms": False, "cat_rating": "CAT II 600 V"}, ["multimeter", "dmm", "basic"]),
    ("VLT-TST-MG-DMM300", "Messgrad DMM300 auto-ranging multimeter", "29.90",
     {"counts": 6000, "true_rms": False, "auto_ranging": True, "cat_rating": "CAT III 600 V"},
     ["multimeter", "dmm", "auto-ranging"]),
    ("VLT-TST-MG-DMM600", "Messgrad DMM600 true-RMS multimeter (CAT III 600 V)", "59.90",
     {"counts": 6000, "true_rms": True, "auto_ranging": True, "cat_rating": "CAT III 600 V"},
     ["multimeter", "dmm", "true-rms", "auto-ranging"]),
    ("VLT-TST-MG-CM400", "Messgrad CM400 AC/DC clamp meter 400 A", "49.90",
     {"range_a": 400, "true_rms": True}, ["clamp-meter", "multimeter", "current"]),
    ("VLT-TST-MG-BM55", "Messgrad BM55 bench multimeter 5½ digit", "249.00",
     {"digits": "5.5", "interface": "USB"}, ["bench-multimeter", "multimeter", "lab", "precision"]),
    ("VLT-TST-LEADS-SIL", "Silicone multimeter test leads with probes", "9.90",
     {"cat_rating": "CAT III 1000 V"}, ["test-leads", "probes", "multimeter"]),
    ("VLT-TST-CROC-P10", "Alligator clip test leads — pack of 10", "3.90", {"pack_size": 10},
     ["test-leads", "alligator-clips", "crocodile-clips"]),
    ("VLT-TST-COMPTEST", "Component tester for transistors, LCR and diodes", "16.90",
     {"measures": "transistors, diodes, resistance, inductance, capacitance"},
     ["component-tester", "lcr", "transistor-tester"]),
    ("VLT-TST-LOGIC8", "USB logic analyzer 8 channels 24 MHz", "12.90", {"channels": 8, "sample_rate_mhz": 24},
     ["logic-analyzer", "usb", "debug", "protocol"]),
    ("VLT-TST-SCOPE-POCKET", "Pocket oscilloscope 1 channel 10 MHz", "69.90", {"channels": 1, "bandwidth_mhz": 10},
     ["oscilloscope", "scope", "portable"]),
)

BATTERIES = (
    ("VLT-BAT-HOLD-2AA-P5", "Battery holder 2x AA with leads — pack of 5", "2.40", {"cells": "2 x AA", "pack_size": 5},
     ["battery-holder", "aa", "holder"], None),
    ("VLT-BAT-HOLD-4AA-P5", "Battery holder 4x AA with switch — pack of 5", "2.90", {"cells": "4 x AA",
                                                                                     "pack_size": 5},
     ["battery-holder", "aa", "holder", "switch"], None),
    ("VLT-BAT-HOLD-18650-P5", "Battery holder 1x 18650, PCB — pack of 5", "2.90", {"cells": "1 x 18650",
                                                                                   "pack_size": 5},
     ["battery-holder", "18650", "holder"], None),
    ("VLT-BAT-SNAP9V-P10", "9 V battery snap clip with leads — pack of 10", "1.90", {"pack_size": 10},
     ["battery-clip", "9v", "snap"], None),
    ("VLT-BAT-LIPO-500", "LiPo battery 3.7 V 500 mAh with 2-pin connector", "4.90",
     {"voltage_v": 3.7, "capacity_mah": 500, "chemistry": "LiPo"}, ["lipo", "battery", "3.7v", "500mah"], EU_ONLY),
    ("VLT-BAT-LIPO-1000", "LiPo battery 3.7 V 1000 mAh with 2-pin connector", "6.90",
     {"voltage_v": 3.7, "capacity_mah": 1000, "chemistry": "LiPo"}, ["lipo", "battery", "3.7v", "1000mah"], EU_ONLY),
    ("VLT-BAT-LIPO-2000", "LiPo battery 3.7 V 2000 mAh with 2-pin connector", "8.90",
     {"voltage_v": 3.7, "capacity_mah": 2000, "chemistry": "LiPo"}, ["lipo", "battery", "3.7v", "2000mah"], EU_ONLY),
    ("VLT-BAT-18650-3000", "18650 Li-ion cell 3000 mAh, protected", "7.90",
     {"voltage_v": 3.6, "capacity_mah": 3000, "chemistry": "Li-ion", "protected": True},
     ["18650", "li-ion", "battery", "cell", "3000mah"], EU_ONLY),
    ("VLT-BAT-CR2032-P5", "CR2032 3 V lithium coin cell — pack of 5", "3.90",
     {"voltage_v": 3, "capacity_mah": 225, "pack_size": 5}, ["cr2032", "coin-cell", "battery", "lithium"], None),
    ("VLT-BAT-NIMH-AA-P4", "NiMH rechargeable AA 2500 mAh — pack of 4", "11.90",
     {"voltage_v": 1.2, "capacity_mah": 2500, "chemistry": "NiMH", "pack_size": 4},
     ["nimh", "rechargeable", "aa", "battery", "2500mah"], None),
)


def _power_tools(b: _Builder) -> None:
    _table(b, POWER_SUPPLIES, "power-supplies", "VLT-PSU", (40, 900), ["power-supply", "power"],
           lambda n, a: f"{n}. CE marked, short-circuit and over-temperature protected.")
    _table(b, POWER_BANKS, "power-banks", "VLT-PB", (60, 600),
           ["power-bank", "battery", "usb-c", "charger", "portable"],
           lambda n, a: (f"{n}. {a['capacity_mah']} mAh ({a['energy_wh']} Wh) Li-ion pack with {a['output_w']} W "
                         f"output; ports: {a['ports']}. Pass-through charging and LED fuel gauge."))
    _table(b, HEADLAMPS, "headlamps", "VLT-HL-STW", (40, 500), ["headlamp", "head-torch", "torch", "light"],
           lambda n, a: f"{n}. Spot and flood beams, lock-out mode, comfortable elastic headband.",
           brand="Strahlwerk")
    _table(b, FLASHLIGHTS, "flashlights", "VLT-FL-STW", (40, 500), ["flashlight", "torch", "light"],
           lambda n, a: f"{n}. Aluminium body, multiple brightness modes, lanyard and clip included.",
           brand="Strahlwerk")
    _table(b, MULTITOOLS, "multitools", "VLT-MT-ZW", (40, 400), ["multitool", "multi-tool", "tool"],
           lambda n, a: f"{n}. Stainless steel construction, belt pouch, 10-year warranty.", brand="Zangwerk")
    _table(b, SOLDERING, "soldering", "VLT-SLD", (60, 900), ["soldering"],
           lambda n, a: f"{n}. For electronics assembly and repair.", brand="Loetwerk")
    _table(b, HAND_TOOLS, "hand-tools", "VLT-HT", (60, 700), ["hand-tool", "tool"],
           lambda n, a: f"{n}. Workshop quality for electronics and maker benches.", brand="Zangwerk")
    _table(b, TEST_EQUIPMENT, "test-equipment", "VLT-TST", (30, 500), ["test-equipment", "measurement"],
           lambda n, a: f"{n}. Supplied with leads, batteries where needed and a quick-start guide.",
           brand="Messgrad")
    for sku, name, price, attrs, tags, ships in BATTERIES:
        b.add(sku, name, "batteries", price,
              description=(f"{name.split(' — ')[0]}."
                           + (" Shipped within the EU only (lithium cell transport rules)." if ships else "")),
              tags=[*tags, "batteries", "power"], attributes=dict(attrs), family="VLT-BAT", stock=(80, 1500),
              ships_to=list(ships) if ships else None)


# --------------------------------------------------------------------------- brand overrides & profile


def _fix_brands(items: list[dict[str, Any]]) -> None:
    """Partner brands keep their own names; generic tables default to Voltline."""
    for it in items:
        if it["sku"].startswith(("VLT-HT-CALIPER", "VLT-HT-CUTMAT", "VLT-HT-HEATGUN", "VLT-HT-PCBVISE")):
            it["brand"] = "Voltline"
        if it["sku"].startswith(("VLT-SLD-SAC305", "VLT-SLD-FLUX", "VLT-SLD-WICK", "VLT-SLD-PUMP",
                                 "VLT-SLD-HELPHANDS", "VLT-SLD-TIPCLEAN")):
            it["brand"] = "Voltline"
        if it["sku"].startswith(("VLT-TST-LEADS", "VLT-TST-CROC", "VLT-TST-COMPTEST", "VLT-TST-LOGIC",
                                 "VLT-TST-SCOPE")):
            it["brand"] = "Voltline"


PROFILE = VendorProfile(
    vendor_id=VENDOR_ID,
    name="Voltline Components",
    description=(
        "Berlin-based distributor of electronic components, maker boards, tools and test equipment, founded in "
        "2014. Same-day dispatch from Berlin on orders placed before 15:00 CET; volume pricing from 10 units."
    ),
    categories=["resistors", "potentiometers", "capacitors", "semiconductors", "leds", "dev-boards", "sensors",
                "displays", "motors", "connectors", "jumper-wires", "breadboards", "wire", "cables",
                "power-supplies", "power-banks", "batteries", "headlamps", "flashlights", "multitools", "soldering",
                "hand-tools", "test-equipment"],
    ships_to=["DE", "AT", "CH", "NL", "BE", "FR", "PL", "CZ", "DK", "SE", "FI", "NO", "GB", "IT", "ES"],
    currency=CURRENCY,
    access_price="0.02",
    account_id="acct_voltline",
    contact_email="ops@voltline-components.example",
    homepage="https://voltline-components.example",
    payment_methods=["card", "bank_transfer"],
    shipping=ShippingPolicy(flat="4.90", free_over="50.00"),
    volume_discounts=[VolumeTier(min_quantity=10, percent=5), VolumeTier(min_quantity=100, percent=12)],
    policies=PolicyOverrides(returns="14-day returns on unopened items."),
)


def build_items() -> list[dict[str, Any]]:
    """The raw product dicts (sorted by SKU) before validation into ``ProductInput``."""
    b = _Builder()
    _resistors(b)
    _potentiometers(b)
    _ceramics(b)
    _electrolytics(b)
    _semiconductors(b)
    _leds(b)
    _boards_sensors(b)
    _interconnect(b)
    _cables(b)
    _power_tools(b)
    _fix_brands(b.items)
    return sorted(b.items, key=lambda it: it["sku"])


def build_catalog() -> SeedCatalog:
    """Build the Voltline Components seed catalog (deterministic; about 600 SKUs)."""
    products = [ProductInput.model_validate(it) for it in build_items()]
    return SeedCatalog(profile=PROFILE.model_copy(deep=True), products=products)
