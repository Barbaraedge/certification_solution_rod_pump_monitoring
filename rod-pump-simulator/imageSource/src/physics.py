"""Simplified model of a well with a sucker-rod (beam) pump.

For each stroke it generates the surface dynamometer card (position vs.
load) and the scalar variables that match the active fault. The values are
plausible for a demo; they do not come from a real well.
"""
import math
import random

CARD_POINTS = 200       # points per card (100 upstroke + 100 downstroke)
STROKE_M = 3.0          # stroke length

FAULTS = (
    "normal",
    "fluid_pound",
    "gas_lock",
    "pump_wear",
    "rod_break",
    "comms_loss",
)


def _smooth(x):
    """Smoothstep 0..1."""
    x = min(max(x, 0.0), 1.0)
    return x * x * (3 - 2 * x)


def _noise(sigma):
    return random.gauss(0.0, sigma)


def card(fault, ref, fill, wear):
    """Return (positions, loads) for one stroke.

    ref: dict with the reference max_load / min_load (kN).
    fill: pump fillage, fraction 0..1.
    wear: leakage loss, fraction 0..1 (pump_wear only).
    """
    s = STROKE_M
    fmax, fmin = ref["max_load"], ref["min_load"]
    n = CARD_POINTS // 2

    # Shape parameters per fault
    up_width = 0.12          # fraction of the stroke to pick up the load
    down_width = 0.12        # fraction of the stroke to release it
    down_drop = 0.0          # position (from the top) where the load drops
    if fault == "fluid_pound":
        fmax *= 1.05
        down_drop = (1.0 - fill) * s
        down_width = 0.05
    elif fault == "gas_lock":
        up_width = 0.45
        down_width = 0.95
        fmax *= 0.93
    elif fault == "pump_wear":
        up_width = 0.12 + 0.35 * wear
        down_width = 0.12 + 0.35 * wear
        fmax = fmin + (fmax - fmin) * (1.0 - 0.4 * wear)
    elif fault == "rod_break":
        fmax, fmin = 0.42 * ref["max_load"], 0.36 * ref["max_load"]

    positions, loads = [], []
    # Upstroke: angle 0..pi
    for i in range(n):
        th = math.pi * i / (n - 1)
        p = s / 2 * (1 - math.cos(th))
        f = fmin + (fmax - fmin) * _smooth(p / (up_width * s))
        f += 0.015 * (fmax - fmin) * math.sin(6 * th)   # rod string oscillation
        positions.append(p)
        loads.append(f + _noise(0.25))
    # Downstroke: angle pi..2pi
    for i in range(n):
        th = math.pi + math.pi * i / (n - 1)
        p = s / 2 * (1 - math.cos(th))
        travel = s - p                                   # from the top
        x = (travel - down_drop) / (down_width * s)
        f = fmax - (fmax - fmin) * _smooth(x)
        f += 0.015 * (fmax - fmin) * math.sin(6 * th)
        positions.append(p)
        loads.append(f + _noise(0.25))
    return positions, loads


def scalars(fault, ref, fill, wear, strokes_per_min, loads):
    """Scalar variables consistent with the generated card."""
    lmax, lmin = max(loads), min(loads)
    if fault == "rod_break":
        flow = 0.0
    elif fault == "gas_lock":
        flow = ref["flow"] * 0.05
    else:
        flow = ref["flow"] * fill * (1.0 - 0.6 * wear)
    span = max(lmax - lmin, 0.1)
    ref_span = ref["max_load"] - ref["min_load"]
    rel_load = span / ref_span                          # 1.0 = normal
    current = 18 + 27 * rel_load + _noise(0.6)
    torque = 12 + 23 * rel_load + _noise(0.5)
    power = 6 + 15 * rel_load + _noise(0.4)
    return {
        "strokes_per_min": strokes_per_min + _noise(0.05),
        "max_load": lmax,
        "min_load": lmin,
        "pump_fill_pct": max(100 * fill + _noise(0.8), 0.0),
        "motor_current": current,
        "gearbox_torque": torque,
        "vfd_frequency": 48 + _noise(0.1),
        "tubing_pressure": 8 + 5 * min(flow / ref["flow"], 1.2) + _noise(0.15),
        "casing_pressure": 4.5 + (2.5 if fault == "gas_lock" else 0) + _noise(0.1),
        "wellhead_temp": 40 + 3 * min(flow / ref["flow"], 1.2) + _noise(0.2),
        "gross_flow": max(flow + _noise(0.3), 0.0),
        "water_cut_pct": 65 + _noise(0.5),
        "power_kw": power,
    }


def fill_for(fault, cfg):
    base = {
        "normal": 0.95,
        "fluid_pound": cfg.get("fluidPoundFill", 0.6),
        "gas_lock": 0.3,
        "pump_wear": 0.93,
        "rod_break": 0.0,
        "comms_loss": 0.95,
    }[fault]
    return min(max(base + _noise(0.015), 0.0), 1.0)
