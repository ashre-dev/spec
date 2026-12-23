"""Lifecycle demo scenarios: deterministic catalog refresh plans for the reference vendors.

``refresh_plan(vendor_id, products)`` returns a ``RefreshPlan`` that a vendor applies in order:
additions → price_changes → deprecations → discontinuations.

* ``voltline-components`` → **"2027-Q1 range refresh"**: ~40 additions (incl. successor models),
  ~60 price changes (up and down), ~30 deprecations each with a successor, ~10 discontinuations
  (a few with a successor, most without).
* ``kestrel-outdoor`` → **"Spring 2027 collection"**: ~10 additions, ~15 price changes,
  ~8 deprecations with successors, ~3 discontinuations.

The plan is computed against the ``products`` passed in (the vendor's current catalog), so it is
always valid for that catalog:

* it only references SKUs present in ``products`` or added by the plan itself;
* additions never collide with existing SKUs (already-present ones are skipped);
* the SKU sets of price changes, deprecations and discontinuations are disjoint;
* a deprecation targets an ``active`` product; a discontinuation an ``active`` or ``deprecated`` one;
* every ``replaced_by`` names a plan addition or an existing ``active`` product that the plan does
  not deprecate or discontinue, so successors are purchasable afterwards and no cycle can form;
* products that are already someone's successor (``replaced_by`` target) are never retired.

The same input always yields the same plan.
"""

from __future__ import annotations

import hashlib
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Iterable, Mapping, Sequence

from pydantic import BaseModel

from ..protocol.models import Product, ProductInput
from .models import LifecycleOp, PriceChange, RefreshPlan

__all__ = ["refresh_plan", "SCENARIO_NAMES"]

SCENARIO_NAMES: dict[str, str] = {
    "voltline-components": "2027-Q1 range refresh",
    "kestrel-outdoor": "Spring 2027 collection",
}

_CENT = Decimal("0.01")


# --------------------------------------------------------------------------- input snapshot


class _Snapshot:
    """Normalized view of the vendor's current products, keyed by SKU."""

    def __init__(self, products: Sequence[ProductInput | Product | Mapping[str, Any]]) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        for p in products:
            row = p.model_dump(mode="json") if isinstance(p, BaseModel) else dict(p)
            sku = str(row["sku"]).strip().upper()
            row["sku"] = sku
            row["status"] = str(row.get("status") or "active")
            self.rows[sku] = row
        self.protected: set[str] = {
            str(r["replaced_by"]).upper() for r in self.rows.values()
            if r.get("replaced_by") and r["status"] != "discontinued"
        }

    def has(self, sku: str) -> bool:
        return sku in self.rows

    def status(self, sku: str) -> str | None:
        row = self.rows.get(sku)
        return row["status"] if row else None

    def price(self, sku: str) -> Decimal:
        return Decimal(str(self.rows[sku]["price"]))

    def skus(self) -> list[str]:
        return sorted(self.rows)


# --------------------------------------------------------------------------- plan builder


class _PlanBuilder:
    """Accumulates operations and enforces the plan invariants as they are added."""

    def __init__(self, name: str, vendor_id: str, snap: _Snapshot) -> None:
        self.name = name
        self.vendor_id = vendor_id
        self.snap = snap
        self.additions: list[ProductInput] = []
        self.added: set[str] = set()
        self.deprecations: list[LifecycleOp] = []
        self.discontinuations: list[LifecycleOp] = []
        self.price_changes: list[PriceChange] = []
        self.retired: set[str] = set()      # deprecated or discontinued by this plan
        self.repriced: set[str] = set()
        self.successors: set[str] = set()

    # ---- additions
    def add(self, product: Mapping[str, Any]) -> None:
        item = ProductInput.model_validate(product)
        if self.snap.has(item.sku) or item.sku in self.added:
            return
        self.additions.append(item)
        self.added.add(item.sku)

    # ---- successor eligibility
    def successor_ok(self, sku: str | None) -> bool:
        if not sku:
            return False
        if sku in self.added:
            return True
        return self.snap.status(sku) == "active" and sku not in self.retired

    def _retirable(self, sku: str, allowed: tuple[str, ...]) -> bool:
        return (self.snap.status(sku) in allowed and sku not in self.retired and sku not in self.repriced
                and sku not in self.successors and sku not in self.snap.protected)

    # ---- lifecycle
    def deprecate(self, sku: str, replaced_by: str, reason: str) -> None:
        if sku == replaced_by or not self._retirable(sku, ("active",)) or not self.successor_ok(replaced_by):
            return
        self.deprecations.append(LifecycleOp(sku=sku, replaced_by=replaced_by, reason=reason))
        self.retired.add(sku)
        self.successors.add(replaced_by)

    def discontinue(self, sku: str, reason: str, replaced_by: str | None = None) -> None:
        if not self._retirable(sku, ("active", "deprecated")):
            return
        if replaced_by is not None and (replaced_by == sku or not self.successor_ok(replaced_by)):
            replaced_by = None
        self.discontinuations.append(LifecycleOp(sku=sku, replaced_by=replaced_by, reason=reason))
        self.retired.add(sku)
        if replaced_by:
            self.successors.add(replaced_by)

    # ---- prices
    def repriceable(self, sku: str) -> bool:
        return (self.snap.status(sku) == "active" and sku not in self.retired and sku not in self.repriced
                and sku not in self.successors)

    def reprice(self, sku: str, percent: int) -> bool:
        if not self.repriceable(sku):
            return False
        old = self.snap.price(sku)
        new = (old * (Decimal(100 + percent) / 100)).quantize(_CENT, rounding=ROUND_HALF_UP)
        if new == old:
            new = old + _CENT if percent > 0 else old - _CENT
        if new < Decimal("0.05"):
            return False
        self.price_changes.append(PriceChange(sku=sku, price=str(new)))
        self.repriced.add(sku)
        return True

    def build(self) -> RefreshPlan:
        return RefreshPlan(name=self.name, vendor_id=self.vendor_id, additions=self.additions,
                           price_changes=self.price_changes, deprecations=self.deprecations,
                           discontinuations=self.discontinuations)


def _rank(seed: str, skus: Iterable[str]) -> list[str]:
    """Stable pseudo-random order: SKUs sorted by sha256(seed + sku)."""
    return sorted(skus, key=lambda s: hashlib.sha256(f"{seed}:{s}".encode()).hexdigest())


def _pick(seed: str, sku: str, choices: Sequence[int]) -> int:
    return choices[int(hashlib.sha256(f"{seed}#{sku}".encode()).hexdigest()[:8], 16) % len(choices)]


# --------------------------------------------------------------------------- Voltline: 2027-Q1 range refresh

_VLT = {"currency": "EUR"}

_VOLTLINE_ADDITIONS: list[dict[str, Any]] = [
    {"sku": "VLT-PB-20000-PD45-G2", "name": "Voltline 20000 mAh USB-C PD power bank 45 W (Gen 2)",
     "description": ("Gen 2 of our best-selling 20000 mAh (74 Wh) power bank: 45 W USB-C PD, 12 % lighter, "
                     "percentage display and pass-through charging. Ports: 2x USB-C PD, 1x USB-A."),
     "category": "power-banks", "price": "49.90", "stock": 400, "family": "VLT-PB", "brand": "Voltline",
     "tags": ["power-bank", "battery", "usb-c", "usb-pd", "20000mah", "20000", "45w", "laptop", "charger", "gen2"],
     "attributes": {"capacity_mah": 20000, "output_w": 45, "usb_c": True, "usb_pd": True,
                    "ports": "2x USB-C PD, 1x USB-A", "energy_wh": 74, "weight_g": 350, "display": "percentage"}},
    {"sku": "VLT-DEV-NOVA8-R2", "name": "Voltline Nova 8 R2 dev board (8-bit, 20 MHz, USB-C)",
     "description": "Revision 2 of the Nova 8: 20 MHz, 48 KB flash, native USB-C and a reset-safe bootloader.",
     "category": "dev-boards", "price": "15.90", "stock": 600, "family": "VLT-DEV-NOVA", "brand": "Voltline",
     "tags": ["dev-board", "development-board", "microcontroller", "8-bit", "5v", "maker", "r2"],
     "attributes": {"mcu_bits": 8, "clock_mhz": 20, "flash_kb": 48, "ram_kb": 6, "logic_v": 5, "gpio_count": 20,
                    "usb_c": True}},
    {"sku": "VLT-DEV-NOVAAIR-R2", "name": "Voltline Nova Air R2 Wi-Fi 6 + BLE 5 dev board",
     "description": "Revision 2 of the Nova Air with Wi-Fi 6, BLE 5, 8 MB flash and lower deep-sleep current.",
     "category": "dev-boards", "price": "12.90", "stock": 800, "family": "VLT-DEV-NOVA", "brand": "Voltline",
     "tags": ["dev-board", "microcontroller", "wifi", "wi-fi", "wifi6", "ble", "bluetooth", "iot", "r2"],
     "attributes": {"mcu_bits": 32, "clock_mhz": 240, "flash_kb": 8192, "ram_kb": 512, "logic_v": 3.3,
                    "wifi": True, "ble": True, "usb_c": True}},
    {"sku": "VLT-DEV-NOVAAIR-R2-H", "name": "Voltline Nova Air R2 Wi-Fi 6 + BLE 5 dev board with soldered headers",
     "description": "Nova Air R2 with headers fitted, ready for breadboards.",
     "category": "dev-boards", "price": "13.90", "stock": 500, "family": "VLT-DEV-NOVA", "brand": "Voltline",
     "tags": ["dev-board", "microcontroller", "wifi", "wi-fi", "ble", "iot", "headers", "r2"],
     "attributes": {"mcu_bits": 32, "clock_mhz": 240, "flash_kb": 8192, "ram_kb": 512, "logic_v": 3.3,
                    "wifi": True, "ble": True, "usb_c": True, "headers": "soldered"}},
    {"sku": "VLT-SEN-IMU6-R2", "name": "6-axis IMU accelerometer + gyroscope, low-noise (I2C/SPI)",
     "description": "Low-noise 6-axis IMU breakout with I2C and SPI, 3.3 V and 5 V tolerant, on-chip FIFO.",
     "category": "sensors", "price": "5.40", "stock": 900, "family": "VLT-SEN", "brand": "Voltline",
     "tags": ["sensor", "imu", "accelerometer", "gyroscope", "motion", "6-axis", "low-noise"],
     "attributes": {"sensor": "imu", "axes": 6, "interface": "I2C/SPI"}},
    {"sku": "VLT-SEN-DIST-TOF8", "name": "Time-of-flight laser distance sensor 8 m (I2C)",
     "description": "Long-range time-of-flight distance sensor, 4 cm to 8 m, I2C, for robotics and level sensing.",
     "category": "sensors", "price": "16.90", "stock": 400, "family": "VLT-SEN", "brand": "Voltline",
     "tags": ["sensor", "distance", "tof", "time-of-flight", "laser", "lidar", "8m"],
     "attributes": {"sensor": "distance", "method": "time-of-flight", "range_cm": "4..800", "interface": "I2C"}},
    {"sku": "VLT-SEN-TH-BASIC-R2", "name": "Temperature and humidity sensor module I2C (±0.5 °C, ±3 %RH)",
     "description": "Successor to the basic temperature and humidity module: I2C, better accuracy, same price class.",
     "category": "sensors", "price": "3.40", "stock": 1200, "family": "VLT-SEN", "brand": "Voltline",
     "tags": ["sensor", "temperature", "humidity", "i2c", "module"],
     "attributes": {"sensor": "temperature+humidity", "interface": "I2C", "accuracy_c": 0.5, "accuracy_rh_pct": 3}},
    {"sku": "VLT-SLD-LW-IRON65-G2", "name": "Loetwerk 65 W adjustable soldering iron with LCD (Gen 2)",
     "description": "Gen 2 of the Loetwerk adjustable iron: 65 W, LCD temperature readout, 180-480 °C, sleep mode.",
     "category": "soldering", "price": "24.90", "stock": 500, "family": "VLT-SLD", "brand": "Loetwerk",
     "tags": ["soldering", "soldering-iron", "iron", "adjustable", "65w", "lcd"],
     "attributes": {"power_w": 65, "temp_range_c": "180-480", "display": "LCD"}},
    {"sku": "VLT-TST-MG-DMM110", "name": "Messgrad DMM110 digital multimeter with backlight",
     "description": "Successor to the DMM100: 4000 counts, backlit display, continuity buzzer, CAT III 600 V.",
     "category": "test-equipment", "price": "16.90", "stock": 450, "family": "VLT-TST", "brand": "Messgrad",
     "tags": ["test-equipment", "multimeter", "dmm", "basic", "backlight"],
     "attributes": {"counts": 4000, "true_rms": False, "cat_rating": "CAT III 600 V"}},
    {"sku": "VLT-PSU-PD-35W-GAN", "name": "USB-C PD charger 35 W GaN",
     "description": "Compact 35 W GaN USB-C Power Delivery charger, replaces the 30 W model.",
     "category": "power-supplies", "price": "21.90", "stock": 600, "family": "VLT-PSU", "brand": "Voltline",
     "tags": ["power-supply", "charger", "usb-c", "usb-pd", "35w", "gan"],
     "attributes": {"output_w": 35, "usb_pd": True, "ports": "1x USB-C", "gan": True}},
    {"sku": "VLT-PSU-PD-67W-GAN", "name": "USB-C PD charger 67 W GaN, 2 ports",
     "description": "67 W GaN USB-C Power Delivery charger with two USB-C ports; replaces the 65 W model.",
     "category": "power-supplies", "price": "36.90", "stock": 500, "family": "VLT-PSU", "brand": "Voltline",
     "tags": ["power-supply", "charger", "usb-c", "usb-pd", "67w", "gan", "laptop"],
     "attributes": {"output_w": 67, "usb_pd": True, "ports": "2x USB-C", "gan": True}},
    {"sku": "VLT-HL-STW-COB300", "name": "Strahlwerk COB300 wide-beam work headlamp 300 lm (USB-C)",
     "description": "Wide-beam COB work headlamp, 300 lm, motion-sensor switching, USB-C rechargeable.",
     "category": "headlamps", "price": "16.90", "stock": 300, "family": "VLT-HL-STW", "brand": "Strahlwerk",
     "tags": ["headlamp", "head-torch", "torch", "light", "300-lumen", "cob", "work-light", "rechargeable", "usb-c"],
     "attributes": {"lumens": 300, "beam_distance_m": 35, "battery": "1500 mAh Li-ion", "capacity_mah": 1500,
                    "rechargeable": True, "usb_c": True, "water_rating": "IPX4", "weight_g": 60}},
    {"sku": "VLT-CBL-C2C-240W-1M", "name": "USB-C to USB-C cable 240W (5A, EPR) braided — 1 m",
     "description": "Braided USB-C cable rated 240 W (48 V, 5 A, Extended Power Range) with e-marker, 1 m.",
     "category": "cables", "price": "9.90", "stock": 800, "family": "VLT-CBL-C2C-240W", "brand": "Voltline",
     "tags": ["cable", "usb", "usb-c", "type-c", "charging", "240w", "epr", "1m", "braided"],
     "attributes": {"connector_a": "USB-C", "connector_b": "USB-C", "power_w": 240, "length_m": 1.0,
                    "data": "USB 2.0"}},
    {"sku": "VLT-CBL-C2C-240W-2M", "name": "USB-C to USB-C cable 240W (5A, EPR) braided — 2 m",
     "description": "Braided USB-C cable rated 240 W (48 V, 5 A, Extended Power Range) with e-marker, 2 m.",
     "category": "cables", "price": "11.90", "stock": 800, "family": "VLT-CBL-C2C-240W", "brand": "Voltline",
     "tags": ["cable", "usb", "usb-c", "type-c", "charging", "240w", "epr", "2m", "braided"],
     "attributes": {"connector_a": "USB-C", "connector_b": "USB-C", "power_w": 240, "length_m": 2.0,
                    "data": "USB 2.0"}},
    {"sku": "VLT-DSP-OLED242-WHT", "name": "OLED display 2.42 in 128x64 SPI/I2C, white",
     "description": "Large 2.42 in monochrome OLED module, 128x64, selectable SPI or I2C.",
     "category": "displays", "price": "17.90", "stock": 300, "family": "VLT-DSP", "brand": "Voltline",
     "tags": ["display", "screen", "oled", "2.42", "128x64", "module"],
     "attributes": {"size_in": 2.42, "resolution": "128x64", "interface": "SPI/I2C", "colour": "white"}},
]


def _voltline_2w_resistors() -> list[dict[str, Any]]:
    """A new 2 W metal-oxide range (E6 values, 10 ohm to 100k ohm)."""
    from .voltline_components import _ohm_labels  # shared formatting, no circular import at module load

    out = []
    for ohm in [v * d for d in (1, 10, 100, 1000) for v in (10, 15, 22, 33, 47, 68)] + [100_000]:
        human, rkm = _ohm_labels(ohm)
        hl = human.lower()
        out.append({
            "sku": f"VLT-RES-200W-{rkm}-P5",
            "name": f"Resistor {human}Ω ({human} ohm) 2W 5% metal oxide — pack of 5",
            "description": f"{human} ohm ({ohm} Ω) metal oxide resistor, 2 W, 5% tolerance, axial. Pack of 5.",
            "category": "resistors", "price": "0.90", "stock": 1500, "family": "VLT-RES-200W-P5",
            "brand": "Voltline",
            "tags": ["resistor", "resistors", "ohm", "metal-oxide", "through-hole", "axial", hl, f"{hl}ohm",
                     rkm.lower(), str(ohm), "2w", "pack-of-5"],
            "attributes": {"resistance_ohm": ohm, "power_w": 2.0, "tolerance_pct": 5, "pack_size": 5,
                           "technology": "metal oxide", "mounting": "through-hole", "rkm_code": rkm},
        })
    return out


_VOLTLINE_DEPRECATIONS: list[tuple[str, str, str]] = [
    ("VLT-PB-20000-PD45", "VLT-PB-20000-PD45-G2",
     "Replaced by the Gen 2 model (same 20000 mAh and 45 W, 12 % lighter). Sold until stock runs out."),
    ("VLT-DEV-NOVA8", "VLT-DEV-NOVA8-R2", "Superseded by the Nova 8 R2 board (pin-compatible)."),
    ("VLT-DEV-NOVAAIR", "VLT-DEV-NOVAAIR-R2", "Superseded by the Nova Air R2 (Wi-Fi 6, pin-compatible)."),
    ("VLT-DEV-NOVAAIR-H", "VLT-DEV-NOVAAIR-R2-H", "Superseded by the Nova Air R2 with headers."),
    ("VLT-SEN-IMU6", "VLT-SEN-IMU6-R2", "Replaced by the low-noise R2 breakout (same footprint)."),
    ("VLT-SEN-DIST-US", "VLT-SEN-DIST-TOF2", "Ultrasonic module retired; the 2 m time-of-flight sensor replaces it."),
    ("VLT-SEN-TH-BASIC", "VLT-SEN-TH-BASIC-R2", "Replaced by the I2C R2 module with better accuracy."),
    ("VLT-SLD-LW-IRON60", "VLT-SLD-LW-IRON65-G2", "Replaced by the Gen 2 iron with LCD readout."),
    ("VLT-TST-MG-DMM100", "VLT-TST-MG-DMM110", "Replaced by the DMM110 (backlight, CAT III)."),
    ("VLT-PSU-PD-30W", "VLT-PSU-PD-35W-GAN", "Replaced by the 35 W GaN charger."),
    ("VLT-PSU-PD-65W", "VLT-PSU-PD-67W-GAN", "Replaced by the 67 W GaN charger."),
    ("VLT-PSU-USBC-5V2A", "VLT-PSU-USBC-5V3A", "Range consolidated on the 5 V 3 A adapter."),
    ("VLT-HL-STW-COB250", "VLT-HL-STW-COB300", "Replaced by the brighter COB300 work headlamp."),
    ("VLT-BB-400-TRA", "VLT-BB-400-WHI", "Transparent 400-point boards retired; white boards are identical."),
    *[(f"VLT-CBL-C2C-60W-{length}", f"VLT-CBL-C2C-100W-{length}",
       "60 W cables retired; the 100 W (5 A) cable of the same length replaces them.")
      for length in ("0M3", "1M", "2M", "3M")],
    *[(f"VLT-CAP-EL-{code}-16V-P5", f"VLT-CAP-EL-{code}-25V-P5",
       "16 V range consolidated into 25 V parts of the same capacitance (drop-in replacement).")
      for code in ("1U0", "2U2", "4U7", "10U", "22U", "47U", "100U", "220U", "470U", "1000U", "2200U", "4700U")],
]

_VOLTLINE_DISCONTINUATIONS: list[tuple[str, str | None, str]] = [
    *[(f"VLT-CBL-C2MB-{length}", None, "Micro-B cables discontinued; no direct successor.")
      for length in ("0M3", "1M", "2M", "3M")],
    ("VLT-LED-5MM-RGBCA-P10", "VLT-LED-5MM-RGBCC-P10", "Common-anode RGB LEDs discontinued; use common cathode."),
    ("VLT-SEN-GAS-MQ", "VLT-SEN-ENV4", "Heated gas module discontinued; the 4-in-1 environmental sensor replaces it."),
    ("VLT-DSP-EPAPER29", None, "Supplier ended production of this e-paper panel."),
    ("VLT-PSU-BENCH-30V10A", None, "Discontinued by the manufacturer; no successor."),
    ("VLT-MOT-STEP5V-DRV", None, "Discontinued; no successor."),
    ("VLT-LED-10MM-ORG-P25", None, "Low demand; discontinued."),
]

_COST_UP_CATEGORIES = frozenset({"resistors", "capacitors", "semiconductors", "batteries", "wire", "connectors",
                                 "soldering"})


def _voltline_plan(snap: _Snapshot) -> RefreshPlan:
    b = _PlanBuilder(SCENARIO_NAMES["voltline-components"], "voltline-components", snap)
    for item in [*_VOLTLINE_ADDITIONS, *_voltline_2w_resistors()]:
        b.add({**_VLT, **item})
    for sku, successor, reason in _VOLTLINE_DEPRECATIONS:
        b.deprecate(sku, successor, reason)
    for sku, successor, reason in _VOLTLINE_DISCONTINUATIONS:
        b.discontinue(sku, reason, successor)
    target = 60
    for sku in _rank("2027-Q1", snap.skus()):
        if len(b.price_changes) >= target:
            break
        up = snap.rows[sku].get("category") in _COST_UP_CATEGORIES
        pct = _pick("2027-Q1", sku, (5, 8, 10, 12)) if up else -_pick("2027-Q1", sku, (5, 10, 15, 20))
        b.reprice(sku, pct)
    return b.build()


# --------------------------------------------------------------------------- Kestrel: Spring 2027 collection

_FJELL27_ATTRS = {"waterproof_mm": 20000, "breathability_gm2": 20000, "layers": "2.5L", "fit": "regular",
                  "gender": "men", "seams": "fully taped", "recycled": True, "model_year": 2027}
_FJELL27_WEIGHTS = {"S": 320, "M": 335, "L": 350, "XL": 365}


def _fjell27(size: str, colour_code: str, colour: str) -> dict[str, Any]:
    return {
        "sku": f"KST-RJ-FJELL27-{size}-{colour_code}",
        "name": f"Fjell 2.5L Rain Jacket 2027 ({colour}, {size})",
        "description": ("The 2027 Fjell: a lighter 2.5-layer waterproof shell with a recycled face fabric, "
                        "fully taped seams, an adjustable hood and pit zips. Packs into its chest pocket."),
        "category": "rain-jackets", "price": "159.00", "currency": "EUR", "stock": 40, "brand": "Kestrel",
        "family": "KST-RJ-FJELL27",
        "tags": ["rain-jacket", "jacket", "waterproof", "rain", "shell", "hiking", "2.5-layer", "packable", "hood",
                 "men", "recycled", "2027"],
        "attributes": {**_FJELL27_ATTRS, "colour": colour, "size": size, "weight_g": _FJELL27_WEIGHTS[size]},
    }


_KESTREL_ADDITIONS: list[dict[str, Any]] = [
    *[_fjell27(size, "BLK", "Black") for size in ("S", "M", "L", "XL")],
    *[_fjell27(size, "SGE", "Sage") for size in ("M", "L")],
    {"sku": "KST-HL-SAUKKO450R-BLK", "name": "Saukko 450R Rechargeable Headlamp (Black)",
     "description": ("A 450-lumen headlamp with a USB-C rechargeable battery that also accepts AAA cells. "
                     "Spot, flood and red modes; IPX4."),
     "category": "headlamps", "price": "44.00", "currency": "EUR", "stock": 60, "brand": "Saukko Lumen",
     "family": "KST-HL-SAUKKO450R",
     "tags": ["headlamp", "head-torch", "torch", "450-lumen", "rechargeable", "usb-c", "aaa", "red-light"],
     "attributes": {"lumens": 450, "beam_distance_m": 95, "battery": "1250 mAh Li-ion or 3 x AAA",
                    "capacity_mah": 1250, "rechargeable": True, "usb_c": True, "water_rating": "IPX4",
                    "weight_g": 80, "colour": "Black"}},
    *[{"sku": f"KST-BP-TAIVAL30-{code}", "name": f"Taival 30 Daypack ({colour})",
       "description": ("The Taival daypack grows to 30 litres for 2027: a ventilated back panel, stretch side "
                       "pockets, hip-belt pockets and a hydration sleeve."),
       "category": "backpacks", "price": "109.00", "currency": "EUR", "stock": 35, "brand": "Kestrel",
       "family": "KST-BP-TAIVAL30",
       "tags": ["backpack", "daypack", "hiking", "hydration-compatible", "30l"],
       "attributes": {"capacity_l": 30, "weight_g": 960, "colour": colour}}
      for code, colour in (("GRY", "Granite Grey"), ("RED", "Lingonberry Red"))],
    {"sku": "KST-BL-KESA-UPF-M-SND", "name": "Kesä UPF 50 Sun Hoodie (Sand, M)",
     "description": "A lightweight UPF 50 sun hoodie for bright fell summers and paddling trips. Quick-drying.",
     "category": "base-layers", "price": "59.00", "currency": "EUR", "stock": 50, "brand": "Kestrel",
     "family": "KST-BL-KESA-UPF",
     "tags": ["sun-hoodie", "hoodie", "upf", "sun-protection", "summer", "base-layer", "kesa"],
     "attributes": {"upf": 50, "material": "recycled polyester", "fabric_gsm": 120, "colour": "Sand",
                    "size": "M"}},
]

_KESTREL_DEPRECATIONS: list[tuple[str, str, str]] = [
    *[(f"KST-RJ-FJELL-{size}-BLK", f"KST-RJ-FJELL27-{size}-BLK",
       "Replaced by the 2027 Fjell (lighter, recycled fabric). Sold until stock runs out.")
      for size in ("S", "M", "L", "XL")],
    ("KST-HL-SAUKKO400-BLK", "KST-HL-SAUKKO450R-BLK", "Replaced by the rechargeable Saukko 450R."),
    ("KST-HL-SAUKKO400-ORG", "KST-HL-SAUKKO450R-BLK", "Orange discontinued with the model change; see the 450R."),
    ("KST-BP-TAIVAL28-GRY", "KST-BP-TAIVAL30-GRY", "Replaced by the Taival 30 daypack."),
    ("KST-BP-TAIVAL28-RED", "KST-BP-TAIVAL30-RED", "Replaced by the Taival 30 daypack."),
]

_KESTREL_DISCONTINUATIONS: list[tuple[str, str | None, str]] = [
    ("KST-RJ-FJELL-L-RED", "KST-RJ-FJELL27-L-SGE", "Red is not continued in the 2027 Fjell; nearest is Sage."),
    ("KST-FL-HANKI-M-NVY", None, "Navy colourway discontinued."),
    ("KST-SM-LEPOSI-REG", None, "Self-inflating mat discontinued; no direct successor."),
]

_KESTREL_PRICE_RULES: list[tuple[str, int]] = [
    ("KST-IJ-REVON", -20),     # end-of-winter down jacket clearance
    ("KST-IJ-PAKKA", -15),
    ("KST-SB-TALVI", -15),
    ("KST-TS-VAUHTI", 5),      # spring running season
    ("KST-TN-KOTA2", 4),
    ("KST-AC-SOCKS", 5),
]


def _kestrel_plan(snap: _Snapshot) -> RefreshPlan:
    b = _PlanBuilder(SCENARIO_NAMES["kestrel-outdoor"], "kestrel-outdoor", snap)
    for item in _KESTREL_ADDITIONS:
        b.add(item)
    for sku, successor, reason in _KESTREL_DEPRECATIONS:
        b.deprecate(sku, successor, reason)
    for sku, successor, reason in _KESTREL_DISCONTINUATIONS:
        b.discontinue(sku, reason, successor)
    target = 15
    for family, pct in _KESTREL_PRICE_RULES:
        for sku in snap.skus():
            if len(b.price_changes) >= target:
                break
            if snap.rows[sku].get("family") == family:
                b.reprice(sku, pct)
    return b.build()


# --------------------------------------------------------------------------- entry point

_PLANS: dict[str, Callable[[_Snapshot], RefreshPlan]] = {
    "voltline-components": _voltline_plan,
    "kestrel-outdoor": _kestrel_plan,
}


def refresh_plan(vendor_id: str, products: Sequence[ProductInput | Product | Mapping[str, Any]]) -> RefreshPlan:
    """The seasonal refresh plan for ``vendor_id`` computed against its current ``products``.

    Raises ``KeyError`` for a vendor without a scenario. Deterministic: same input, same plan.
    """
    try:
        builder = _PLANS[vendor_id]
    except KeyError:
        raise KeyError(f"no refresh scenario for vendor {vendor_id!r}; available: {sorted(_PLANS)}") from None
    return builder(_Snapshot(products))
