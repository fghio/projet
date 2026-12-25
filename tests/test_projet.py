"""
ProJet test-suite.

Physics tests re-derive every component equation from the station data returned by
the solver (independently of the solver's code structure), check closed-form results
(ideal Brayton cycle), conservation laws (first and second law) and structural
properties (mode round-trips, scaling, optimality). Validation and API tests check
that wrong inputs are reported and that nothing crashes.

Run from the project root:   python3 -m pytest
"""
import copy
import io
import math
import os
import random
import sys
from contextlib import redirect_stdout

import numpy as np
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, ROOT)

from engineCycle import parse_openfoam_style, run_engine
from gui.validation import validate_inputs, diagnose, COMPONENT_KEYS
from src.write.exerciseText import generate_exercise_text, generate_data_section

ENGINES = ["turbojet", "turbofan_SF", "turbofan_AF", "turboprop"]

AIR = {"cp": 1004.7, "gamma": 1.4, "R": 287.05}
HOT = {"cp": 1155, "gamma": 1.33, "R": 286.58}
LHV_DEFAULT = 43e6


def load_preset(engine):
    with open(os.path.join(ROOT, "etc", "inputs", f"input_{engine}")) as f:
        return parse_openfoam_style(f.read())


PRESETS = {e: load_preset(e) for e in ENGINES}


def solve(config):
    with redirect_stdout(io.StringIO()), np.errstate(all="ignore"):
        return run_engine(copy.deepcopy(config))


def evaluate(config):
    """validate -> solve -> check, exactly as the GUI does; returns (results or None, issues)."""
    res, _, issues = diagnose(config, lambda c: (solve(c), ""))
    return res, issues


def station(res, name):
    return next(s for s in res["stations"] if s["name"] == name)


def close(a, b, rel=1e-9, abs_=1e-9):
    return math.isclose(a, b, rel_tol=rel, abs_tol=abs_)


# ---------------------------------------------------------------------------
# Independent check of every governing equation
# ---------------------------------------------------------------------------
def gas(config, section, defaults):
    return {**defaults, **config.get(section, {})}


def expand(T_t, p_t, p_exit, eta, g):
    """real static temperature after expansion from (T_t, p_t) to p_exit"""
    T_is = T_t * (p_exit / p_t) ** ((g["gamma"] - 1) / g["gamma"])
    return T_t - eta * (T_t - T_is)


def nozzle_exit(T_t, p_t, p0, eta, g, convergent):
    """(p_e, T_e) of an adapted or convergent nozzle"""
    gm = g["gamma"]
    if convergent:
        p_crit = p_t * (1 - (gm - 1) / ((gm + 1) * eta)) ** (gm / (gm - 1))
        if p_crit > p0:
            return p_crit, 2 * T_t / (gm + 1)
    return p0, expand(T_t, p_t, p0, eta, g)


def check_physics(config, res):
    """Assert all the cycle equations on a solved case; returns the list of checks done."""
    e = config["engineType"]
    C = config["components"]
    air = gas(config, "airProperties", AIR)
    hot = gas(config, "hotGasProperties", HOT)
    post = gas(config, "postcombustionProperties", HOT)
    lhv = config.get("fuelProperties", {}).get("calorific", LHV_DEFAULT)
    T0, p0, rho = (config["airProperties"][k] for k in ("temperature", "pressure", "density"))
    M, D = C["intake"]["mach"], C["intake"]["Phi"]
    has_ab = "postCombustor" in C and e in ("turbojet", "turbofan_AF")
    eff = lambda comp, key="efficiency": C[comp].get(key, 1.0)  # noqa: E731
    ga = air["gamma"]
    checks = []

    def eq(a, b, what, rel=1e-9):
        assert close(a, b, rel=rel, abs_=1e-9 * max(1.0, abs(b))), f"{e}: {what}: {a} != {b}"
        checks.append(what)

    # flight & intake ------------------------------------------------------
    u0 = M * math.sqrt(ga * air["R"] * T0)
    eq(res["inlet_velocity"], u0, "flight speed")
    m_air = rho * u0 * math.pi * D ** 2 / 4
    m_core = res["mass_flow_main"]
    m_byp = res["mass_flow_secondary"] if e != "turboprop" else 0.0
    eq(m_core + m_byp, m_air, "captured mass flow")

    s1 = station(res, "Air at entrance")
    tau_r = 1 + (ga - 1) / 2 * M ** 2
    eq(s1["temperature"], T0 * tau_r, "ram total temperature")
    eq(s1["pressure"], p0 * tau_r ** (ga / (ga - 1)), "ram total pressure")
    s2 = station(res, "Intake")
    eq(s2["temperature"], s1["temperature"], "intake adiabatic")
    eq(s2["pressure"], eff("intake") * s1["pressure"], "intake pressure recovery")

    # compressors ------------------------------------------------------------
    def compression(name, s_in, s_out):
        beta, eta = C[name]["pressure_ratio"], eff(name)
        eq(s_out["pressure"], beta * s_in["pressure"], f"{name} pressure ratio")
        T_is = s_in["temperature"] * beta ** ((ga - 1) / ga)
        eq(s_out["temperature"], s_in["temperature"] + (T_is - s_in["temperature"]) / eta, f"{name} adiabatic efficiency")

    if e in ("turbofan_SF", "turbofan_AF"):
        s_fan = station(res, "Fan")
        compression("fan", s2, s_fan)
        s_c_in = s_fan
    else:
        s_c_in = s2
    s_c = station(res, "Compressor")
    compression("compressor", s_c_in, s_c)

    # combustor ----------------------------------------------------------------
    s_b = station(res, "Combustor")
    f, mf = s_b["fuel_ratio"], s_b["fuel_mass"]
    eq(s_b["pressure"], eff("combustor", "mechanical_efficiency") * s_c["pressure"], "combustor pressure loss")
    eq((1 + f) * hot["cp"] * s_b["temperature"],
       air["cp"] * s_c["temperature"] + eff("combustor") * f * lhv, "combustor energy balance", rel=1e-9)
    if "outlet_temperature" in C["combustor"]:
        eq(s_b["temperature"], C["combustor"]["outlet_temperature"], "turbine inlet temperature")
    else:
        eq(f, C["combustor"]["fuel_ratio"], "fuel/air ratio")
    eq(mf, f * m_core, "fuel mass flow")

    # turbines ------------------------------------------------------------------
    def turbine_isentropic(name, s_in, s_out):
        eta = eff(name)
        T_is = s_in["temperature"] - (s_in["temperature"] - s_out["temperature"]) / eta
        p = s_in["pressure"] * (T_is / s_in["temperature"]) ** (hot["gamma"] / (hot["gamma"] - 1))
        eq(s_out["pressure"], p, f"{name} expansion")

    def comp_work(name, s_in, s_out, mass):
        return mass * air["cp"] * (s_out["temperature"] - s_in["temperature"]) / eff(name, "mechanical_efficiency")

    def turb_work(name, s_in, s_out, mass):
        return eff(name, "mechanical_efficiency") * mass * hot["cp"] * (s_in["temperature"] - s_out["temperature"])

    if e == "turbojet":
        s_t = station(res, "Turbine HP")
        eq(turb_work("turbine", s_b, s_t, m_core + mf), comp_work("compressor", s2, s_c, m_core), "turbine-compressor power balance")
        turbine_isentropic("turbine", s_b, s_t)
        s_last = s_t
    else:
        s_h = station(res, "Turbine HP")
        eq(turb_work("turbineHigh", s_b, s_h, m_core + mf), comp_work("compressor", s_c_in, s_c, m_core), "HP spool power balance")
        turbine_isentropic("turbineHigh", s_b, s_h)

    if e == "turbofan_SF":
        s_l = station(res, "Turbine LP")
        eq(turb_work("turbineLow", s_h, s_l, m_core + mf), comp_work("fan", s2, s_fan, m_air), "LP spool power balance")
        turbine_isentropic("turbineLow", s_h, s_l)
        s_last = s_l
        eq(m_byp / m_core, C["fan"]["BPR"], "bypass ratio")

    if e == "turbofan_AF":
        s_l = station(res, "Turbine LP")
        eq(s_l["pressure"], s_fan["pressure"], "LPT expands to fan pressure")
        eq(s_l["temperature"], expand(s_h["temperature"], s_h["pressure"], s_fan["pressure"], eff("turbineLow"), hot),
           "LPT adiabatic efficiency")
        eq(turb_work("turbineLow", s_h, s_l, m_core + mf), comp_work("fan", s2, s_fan, m_air), "LP spool power balance (BPR)")
        # mixer
        s_m = station(res, "Mixing zone")
        m_tot = m_core + mf + m_byp
        cp_mix = ((m_core + mf) * hot["cp"] + m_byp * air["cp"]) / m_tot
        eq(s_m["pressure"], s_l["pressure"], "mixer at constant pressure")
        eq(m_tot * cp_mix * s_m["temperature"],
           (m_core + mf) * hot["cp"] * s_l["temperature"] + m_byp * air["cp"] * s_fan["temperature"], "mixer energy balance")
        mix = {"cp": cp_mix,
               "gamma": ((m_core + mf) * hot["gamma"] + m_byp * air["gamma"]) / m_tot,
               "R": ((m_core + mf) * hot["R"] + m_byp * air["R"]) / m_tot}
        s_last = s_m

    if e == "turboprop":
        s_p = station(res, "Turbine LP | Propeller")
        prop = C["propeller"]
        T5, p5, gh = s_h["temperature"], s_h["pressure"], hot["gamma"]
        dHu = hot["cp"] * (T5 - T5 * (p0 / p5) ** ((gh - 1) / gh))
        alpha = res["propeller"]["alpha_power"]
        if "alpha_power" in prop:
            eq(alpha, prop["alpha_power"], "power split α")
        else:
            a_opt = 1 - u0 ** 2 * eff("nozzle") / (2 * (prop.get("efficiency", 1) * prop.get("gearbox_efficiency", 1)
                                                         * eff("turbineLow", "mechanical_efficiency") * eff("turbineLow")) ** 2 * dHu)
            eq(alpha, a_opt, "optimal power split α")
        T_is = T5 - alpha * dHu / hot["cp"]
        eq(s_p["temperature"], T5 - eff("turbineLow") * (T5 - T_is), "power turbine efficiency")
        eq(s_p["pressure"], p5 * (T_is / T5) ** (gh / (gh - 1)), "power turbine expansion")
        P_shaft = turb_work("turbineLow", s_h, s_p, m_core + mf)
        eq(res["propeller"]["shaft_power"], P_shaft, "shaft power")
        s_last = s_p

    # afterburner ------------------------------------------------------------
    mf_ab = 0.0
    if has_ab:
        s_ab = station(res, "PostCombustor")
        f_ab, mf_ab = s_ab["fuel_ratio"], s_ab["fuel_mass"]
        eq(s_ab["pressure"], eff("postCombustor", "mechanical_efficiency") * s_last["pressure"], "afterburner pressure loss")
        bpr = m_byp / m_core
        pre = mix if e == "turbofan_AF" else hot
        eq((1 + f + bpr + f_ab) * post["cp"] * s_ab["temperature"],
           (1 + f + bpr) * pre["cp"] * s_last["temperature"] + eff("postCombustor") * f_ab * lhv, "afterburner energy balance")
        if "outlet_temperature" in C["postCombustor"]:
            eq(s_ab["temperature"], C["postCombustor"]["outlet_temperature"], "afterburner temperature")
        else:
            eq(f_ab, C["postCombustor"]["fuel_ratio"], "afterburner fuel/air ratio")
        eq(mf_ab, f_ab * m_core, "afterburner fuel mass flow")
        s_last = s_ab

    # nozzles & thrust --------------------------------------------------------
    def nozzle(key, name, comp, g, s_in, mass):
        s_e = station(res, name)
        conv = bool(C[comp].get("onlyConvergent", False))
        p_e, T_e = nozzle_exit(s_in["temperature"], s_in["pressure"], p0, eff(comp), g, conv)
        eq(s_e["pressure"], p_e, f"{comp} exit pressure")
        eq(s_e["temperature"], T_e, f"{comp} exit temperature")
        u_e = math.sqrt(2 * g["cp"] * (s_in["temperature"] - T_e))
        eq(res[key]["velocity"], u_e, f"{comp} exit velocity")
        eq(res[key]["mach"], u_e / math.sqrt(g["gamma"] * g["R"] * T_e), f"{comp} exit Mach")
        area = mass * g["R"] * T_e / (p_e * u_e)
        return u_e, mass * u_e + (p_e - p0) * area

    if e == "turbofan_SF":
        u_c, F_c = nozzle("mainNozzle", "Main nozzle", "nozzleMain", hot, s_last, m_core + mf)
        u_b, F_b = nozzle("secondaryNozzle", "Secondary nozzle", "nozzleSecondary", air, s_fan, m_byp)
        thrust = F_c + F_b - m_air * u0
        Pd = 0.5 * (m_core + mf) * (u_c - u0) ** 2 + 0.5 * m_byp * (u_b - u0) ** 2
    else:
        if has_ab:
            g_n = post
        elif e == "turbofan_AF":
            g_n = mix
        else:
            g_n = hot
        m_e = m_core + m_byp + mf + mf_ab
        u_e, F_e = nozzle("mainNozzle", "Nozzle", "nozzle", g_n, s_last, m_e)
        thrust = F_e - m_air * u0
        Pd = 0.5 * m_e * (u_e - u0) ** 2

    perf = res["performance"]
    if e == "turboprop":
        prop = C["propeller"]
        P_prop = P_shaft * prop.get("gearbox_efficiency", 1) * prop.get("efficiency", 1)
        T_prop = P_prop / u0
        thrust += T_prop
        m_p = p0 / (air["R"] * T0) * math.pi * prop["Phi"] ** 2 / 4 * u0
        u_p = T_prop / m_p + u0
        eq(res["propeller"]["velocity"], u_p, "propeller slipstream velocity")
        Pd += 0.5 * m_p * (u_p - u0) ** 2
        eq(perf["TSFC"], mf / (P_shaft * prop.get("gearbox_efficiency", 1)) * 1000, "BSFC")
    else:
        eq(perf["TSFC"], (mf + mf_ab) / thrust, "TSFC")
        eq(perf["impulse"], thrust / m_air, "specific impulse")

    eq(perf["thrust"], thrust, "momentum thrust")
    Pa = (mf + mf_ab) * lhv
    Pp = thrust * u0
    eq(perf["availablePower"], Pa, "fuel power")
    eq(perf["propulsivePower"], Pp, "propulsive power")
    eq(perf["dissipatedPower"], Pd, "kinetic energy loss")
    eq(perf["thermal"], (Pp + Pd) / Pa, "thermal efficiency")
    eq(perf["propulsive"], Pp / (Pp + Pd), "propulsive efficiency")
    eq(perf["global"], perf["thermal"] * perf["propulsive"], "overall = thermal x propulsive")
    return checks


# entropy rise across each adiabatic component (second law)
def entropy_steps(config, res):
    e = config["engineType"]
    C = config["components"]
    air = gas(config, "airProperties", AIR)
    hot = gas(config, "hotGasProperties", HOT)
    post = gas(config, "postcombustionProperties", HOT)
    steps = [("Air at entrance", "Intake", air, "intake")]
    if e.startswith("turbofan"):
        steps += [("Intake", "Fan", air, "fan"), ("Fan", "Compressor", air, "compressor")]
    else:
        steps += [("Intake", "Compressor", air, "compressor")]
    if e == "turbojet":
        steps += [("Combustor", "Turbine HP", hot, "turbine")]
        last = "Turbine HP"
    else:
        steps += [("Combustor", "Turbine HP", hot, "turbineHigh")]
    if e in ("turbofan_SF", "turbofan_AF"):
        steps += [("Turbine HP", "Turbine LP", hot, "turbineLow")]
        last = "Turbine LP"
    if e == "turboprop":
        steps += [("Turbine HP", "Turbine LP | Propeller", hot, "turbineLow")]
        last = "Turbine LP | Propeller"
    has_ab = "postCombustor" in C and e in ("turbojet", "turbofan_AF")
    if e == "turbofan_SF":
        steps += [(last, "Main nozzle", hot, "nozzleMain"), ("Fan", "Secondary nozzle", air, "nozzleSecondary")]
    elif e != "turbofan_AF":
        steps += [("PostCombustor" if has_ab else last, "Nozzle", post if has_ab else hot, "nozzle")]
    out = []
    for a, b, g, comp in steps:
        sa, sb = station(res, a), station(res, b)
        # the solver's isentropic relations use γ: entropy consistent with them uses cp = γR/(γ-1)
        cp = g["gamma"] * g["R"] / (g["gamma"] - 1)
        ds = cp * math.log(sb["temperature"] / sa["temperature"]) - g["R"] * math.log(sb["pressure"] / sa["pressure"])
        out.append((comp, ds))
    return out


# ---------------------------------------------------------------------------
# Random engines
# ---------------------------------------------------------------------------
def random_case(engine, rng):
    T0 = rng.uniform(205, 300)
    p0 = rng.uniform(18e3, 101e3)
    hot_g = rng.uniform(1.30, 1.36)
    cfg = {
        "engineType": engine,
        "airProperties": {"temperature": T0, "pressure": p0, "density": p0 / (287.0 * T0)},
        "hotGasProperties": {"gamma": hot_g, "R": 287.0, "cp": hot_g * 287.0 / (hot_g - 1)},
        "fuelProperties": {"calorific": rng.uniform(42e6, 44e6)},
        "components": {},
    }
    C = cfg["components"]
    eta = lambda lo=0.85: rng.uniform(lo, 1.0)  # noqa: E731
    C["intake"] = {"mach": rng.uniform(0.35, 0.65) if engine == "turboprop" else rng.uniform(0.3, 0.95),
                   "Phi": rng.uniform(0.5, 2.5), "efficiency": eta(0.92)}
    if engine == "turbofan_SF":
        C["fan"] = {"pressure_ratio": rng.uniform(1.3, 2.0), "BPR": rng.uniform(2, 10), "efficiency": eta(), "mechanical_efficiency": eta(0.95)}
    if engine == "turbofan_AF":
        C["fan"] = {"pressure_ratio": rng.uniform(1.8, 3.5), "efficiency": eta(), "mechanical_efficiency": eta(0.95)}
    C["compressor"] = {"pressure_ratio": rng.uniform(4, 30), "efficiency": eta(), "mechanical_efficiency": eta(0.95)}
    C["combustor"] = {"efficiency": eta(0.95), "mechanical_efficiency": eta(0.92)}
    if rng.random() < 0.5:
        C["combustor"]["outlet_temperature"] = rng.uniform(1350, 1900)
    else:
        C["combustor"]["fuel_ratio"] = rng.uniform(0.018, 0.035)
    if engine == "turbojet":
        C["turbine"] = {"efficiency": eta(), "mechanical_efficiency": eta(0.95)}
    else:
        C["turbineHigh"] = {"efficiency": eta(), "mechanical_efficiency": eta(0.95)}
        C["turbineLow"] = {"efficiency": eta(), "mechanical_efficiency": eta(0.95)}
    if engine == "turbofan_SF":
        C["nozzleMain"] = {"efficiency": eta(0.9)}
        C["nozzleSecondary"] = {"efficiency": eta(0.9)}
    else:
        C["nozzle"] = {"efficiency": eta(0.9)}
        if rng.random() < 0.3:
            C["nozzle"]["onlyConvergent"] = True
    if engine in ("turbojet", "turbofan_AF") and rng.random() < 0.4:
        g = rng.uniform(1.28, 1.34)
        cfg["postcombustionProperties"] = {"gamma": g, "R": 287.0, "cp": g * 287.0 / (g - 1)}
        C["postCombustor"] = {"efficiency": eta(0.9), "mechanical_efficiency": eta(0.9)}
        if rng.random() < 0.5:
            C["postCombustor"]["fuel_ratio"] = rng.uniform(0.005, 0.02)
        else:
            C["postCombustor"]["outlet_temperature"] = rng.uniform(1900, 2200)
    if engine == "turboprop":
        C["propeller"] = {"Phi": rng.uniform(2.5, 5), "efficiency": rng.uniform(0.8, 0.9), "gearbox_efficiency": eta(0.95)}
        if rng.random() < 0.6:
            C["propeller"]["alpha_power"] = rng.uniform(0.7, 0.95)
    return cfg


def ideal_case(engine):
    """all components ideal, one gas, (practically) negligible fuel mass"""
    cfg = copy.deepcopy(PRESETS[engine])
    cfg["airProperties"].update({"cp": 1004.5, "gamma": 1.4, "R": 287.0})
    cfg["hotGasProperties"] = {"cp": 1004.5, "gamma": 1.4, "R": 287.0}
    cfg["fuelProperties"] = {"calorific": 1e12}
    cfg["components"].pop("postCombustor", None)
    cfg.pop("postcombustionProperties", None)
    for name, block in cfg["components"].items():
        for key in ("efficiency", "mechanical_efficiency", "gearbox_efficiency"):
            if key in COMPONENT_KEYS[name]:
                block[key] = 1.0
        block.pop("onlyConvergent", None)
    cfg["components"]["combustor"] = {"outlet_temperature": 1500.0, "efficiency": 1.0, "mechanical_efficiency": 1.0}
    return cfg


# ===========================================================================
# Physics
# ===========================================================================
@pytest.mark.parametrize("engine", ENGINES)
def test_presets_satisfy_all_equations(engine):
    res = solve(PRESETS[engine])
    assert len(check_physics(PRESETS[engine], res)) > 20


@pytest.mark.parametrize("engine", ENGINES)
def test_presets_are_clean(engine):
    res, issues = evaluate(PRESETS[engine])
    assert res is not None
    assert [i for i in issues if i["level"] != "info"] == []


# reference values of the shipped examples (validated by the equation checks above)
REFERENCE = {
    "turbojet":    {"thrust": 92330.83341, "TSFC": 4.9279e-05, "global": 0.11302},
    "turbofan_SF": {"thrust": 91131.71213, "TSFC": 2.0301e-05, "global": 0.27435},
    "turbofan_AF": {"thrust": 27566.41351, "TSFC": 2.4835e-05, "global": 0.22426},
    "turboprop":   {"thrust": 65033.96684, "TSFC": 9.4508e-05, "global": 0.24436},
}


@pytest.mark.parametrize("engine", ENGINES)
def test_reference_values(engine):
    perf = solve(PRESETS[engine])["performance"]
    for key, value in REFERENCE[engine].items():
        assert math.isclose(perf[key], value, rel_tol=1e-4), (key, perf[key], value)


@pytest.mark.parametrize("engine", ENGINES)
def test_random_engines_satisfy_all_equations(engine):
    rng = random.Random(1234 + ENGINES.index(engine))
    solved = rejected = 0
    for _ in range(300):
        cfg = random_case(engine, rng)
        res, issues = evaluate(cfg)
        if res is None:
            rejected += 1
            assert any(i["level"] == "error" for i in issues)
            continue
        solved += 1
        check_physics(cfg, res)
        for comp, ds in entropy_steps(cfg, res):
            assert ds > -1e-7, f"{engine} {comp}: entropy decreases ({ds})"
        assert 0 < res["performance"]["thermal"] < 1
        assert 0 < res["performance"]["propulsive"] <= 1
    assert solved >= 200, (solved, rejected)


@pytest.mark.parametrize("engine", ["turbojet", "turbofan_SF", "turbofan_AF"])
def test_ideal_cycle_matches_brayton(engine):
    """ideal components: η_th = 1 - 1/(τr·τc) for turbojet and both turbofans"""
    cfg = ideal_case(engine)
    res = solve(cfg)
    g = 1.4
    tau_r = 1 + (g - 1) / 2 * cfg["components"]["intake"]["mach"] ** 2
    beta = cfg["components"]["compressor"]["pressure_ratio"] * cfg["components"].get("fan", {}).get("pressure_ratio", 1)
    exact = 1 - 1 / (tau_r * beta ** ((g - 1) / g))
    assert math.isclose(res["performance"]["thermal"], exact, rel_tol=1e-6)


@pytest.mark.parametrize("engine", ENGINES)
def test_ideal_components_are_isentropic(engine):
    cfg = ideal_case(engine)
    res = solve(cfg)
    for comp, ds in entropy_steps(cfg, res):
        assert abs(ds) < 1e-6, (comp, ds)


@pytest.mark.parametrize("engine", ["turbojet", "turbofan_SF", "turbofan_AF"])
def test_first_law_closes(engine):
    """with ideal mechanics: enthalpy out = enthalpy in + burnt fuel (cp·T convention of the solver)"""
    cfg = copy.deepcopy(PRESETS[engine])
    for block in cfg["components"].values():
        if "mechanical_efficiency" in block and block is not cfg["components"]["combustor"]:
            block["mechanical_efficiency"] = 1.0
    cfg["components"].pop("postCombustor", None)
    res = solve(cfg)
    air, hot = gas(cfg, "airProperties", AIR), gas(cfg, "hotGasProperties", HOT)
    m_c, m_b = res["mass_flow_main"], res["mass_flow_secondary"]
    s_b = station(res, "Combustor")
    lhv = cfg.get("fuelProperties", {}).get("calorific", LHV_DEFAULT)
    e_in = (m_c + m_b) * air["cp"] * station(res, "Air at entrance")["temperature"] \
        + cfg["components"]["combustor"].get("efficiency", 1) * s_b["fuel_mass"] * lhv
    if engine == "turbojet":
        e_out = (m_c + s_b["fuel_mass"]) * hot["cp"] * station(res, "Turbine HP")["temperature"]
    else:
        e_out = (m_c + s_b["fuel_mass"]) * hot["cp"] * station(res, "Turbine LP")["temperature"] \
            + m_b * air["cp"] * station(res, "Fan")["temperature"]
    assert math.isclose(e_in, e_out, rel_tol=1e-9)


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("part", ["combustor", "postCombustor"])
def test_temperature_and_fuel_ratio_modes_are_inverse(engine, part):
    cfg = copy.deepcopy(PRESETS[engine])
    if part == "postCombustor":
        if engine not in ("turbojet", "turbofan_AF"):
            pytest.skip("no afterburner")
        cfg["components"]["postCombustor"] = {"fuel_ratio": 0.015, "efficiency": 0.95, "mechanical_efficiency": 0.95}
        cfg.setdefault("postcombustionProperties", {"gamma": 1.3, "cp": 1243, "R": 286.6})
    res = solve(cfg)
    s = station(res, "Combustor" if part == "combustor" else "PostCombustor")
    block = cfg["components"][part]
    swapped = copy.deepcopy(cfg)
    sb = swapped["components"][part]
    if "outlet_temperature" in block:
        del sb["outlet_temperature"]
        sb["fuel_ratio"] = s["fuel_ratio"]
    else:
        del sb["fuel_ratio"]
        sb["outlet_temperature"] = s["temperature"]
    res2 = solve(swapped)
    assert math.isclose(res2["performance"]["thrust"], res["performance"]["thrust"], rel_tol=1e-10)
    assert math.isclose(res2["performance"]["TSFC"], res["performance"]["TSFC"], rel_tol=1e-10)


@pytest.mark.parametrize("engine", ENGINES)
def test_size_scaling(engine):
    """doubling every diameter: thrust x4, specific quantities unchanged"""
    cfg = copy.deepcopy(PRESETS[engine])
    base = solve(cfg)["performance"]
    cfg["components"]["intake"]["Phi"] *= 2
    if engine == "turboprop":
        cfg["components"]["propeller"]["Phi"] *= 2
    big = solve(cfg)["performance"]
    assert math.isclose(big["thrust"], 4 * base["thrust"], rel_tol=1e-10)
    for key in ("TSFC", "thermal", "propulsive", "global"):
        assert math.isclose(big[key], base[key], rel_tol=1e-10)


def test_optimal_alpha_is_near_the_true_maximum():
    """the textbook α_opt neglects fuel mass and turbine reheat: it must be within 0.01 of
    the numerical optimum of the model, with a thrust loss below 0.01 %"""
    cfg = copy.deepcopy(PRESETS["turboprop"])
    cfg["components"]["propeller"].pop("alpha_power")
    res = solve(cfg)
    a_opt, t_opt = res["propeller"]["alpha_power"], res["performance"]["thrust"]

    def thrust(a):
        c = copy.deepcopy(cfg)
        c["components"]["propeller"]["alpha_power"] = a
        return solve(c)["performance"]["thrust"]

    t_best, a_best = max((thrust(a_opt + d / 2000), a_opt + d / 2000) for d in range(-60, 61))
    assert abs(a_best - a_opt) < 0.01
    assert (t_best - t_opt) / t_best < 1e-4
    assert thrust(a_opt - 0.05) < t_opt and thrust(a_opt + 0.05) < t_opt


def test_thrust_grows_with_turbine_inlet_temperature():
    thrusts = []
    for T4 in range(1300, 2001, 50):
        cfg = copy.deepcopy(PRESETS["turbojet"])
        cfg["components"].pop("postCombustor")
        cfg["components"]["combustor"]["outlet_temperature"] = T4
        thrusts.append(solve(cfg)["performance"]["thrust"])
    assert all(b > a for a, b in zip(thrusts, thrusts[1:]))


def test_afterburner_increases_thrust_and_consumption():
    cfg = copy.deepcopy(PRESETS["turbojet"])
    on = solve(cfg)["performance"]
    cfg["components"].pop("postCombustor")
    off = solve(cfg)["performance"]
    assert on["thrust"] > off["thrust"] and on["TSFC"] > off["TSFC"]


@pytest.mark.parametrize("beta, choked", [(15.0, True), (1.5, False)])
def test_convergent_nozzle_choked_and_unchoked(beta, choked):
    cfg = copy.deepcopy(PRESETS["turbojet"])
    cfg["components"].pop("postCombustor")
    cfg["components"]["nozzle"]["onlyConvergent"] = True
    cfg["components"]["compressor"]["pressure_ratio"] = beta
    cfg["components"]["combustor"]["outlet_temperature"] = 1100
    cfg["components"]["intake"]["mach"] = 0.3
    res = solve(cfg)
    check_physics(cfg, res)
    p_e = station(res, "Nozzle")["pressure"]
    p0 = cfg["airProperties"]["pressure"]
    if choked:
        # exactly 1 when cp = γR/(γ-1); the default hot gas is consistent to 5e-5
        assert math.isclose(res["mainNozzle"]["mach"], 1.0, rel_tol=1e-4) and p_e > p0
    else:
        assert res["mainNozzle"]["mach"] < 1 and math.isclose(p_e, p0)


def test_separate_flow_convergent_pressure_thrust():
    cfg = copy.deepcopy(PRESETS["turbofan_SF"])
    cfg["components"]["nozzleMain"]["onlyConvergent"] = True
    cfg["components"]["nozzleSecondary"]["onlyConvergent"] = True
    check_physics(cfg, solve(cfg))


def test_ideal_turbojet_nozzle_reaches_ambient_isentropically():
    cfg = ideal_case("turbojet")
    res = solve(cfg)
    s_t, s_e = station(res, "Turbine HP"), station(res, "Nozzle")
    p0 = cfg["airProperties"]["pressure"]
    assert math.isclose(s_e["temperature"], s_t["temperature"] * (p0 / s_t["pressure"]) ** (0.4 / 1.4), rel_tol=1e-12)


def test_cli_prints_the_returned_results():
    cfg = PRESETS["turbojet"]
    out = io.StringIO()
    with redirect_stdout(out):
        res = run_engine(copy.deepcopy(cfg))
    text = out.getvalue()
    assert f"Thrust  = {res['performance']['thrust'] / 1000:.2f} kN" in text
    assert f"Temperature total = {station(res, 'Combustor')['temperature']:.2f} K" in text


def test_input_parser_reads_booleans_and_numbers():
    cfg = parse_openfoam_style("""
        engineType turbojet;
        components
        {
            nozzle
            {
                onlyConvergent False;
                efficiency 0.97;
            }
            compressor
            {
                pressure_ratio 15;
            }
        }
        fuelProperties
        {
            calorific 43e6;
        }
    """)
    assert cfg["components"]["nozzle"]["onlyConvergent"] is False
    assert cfg["components"]["nozzle"]["efficiency"] == 0.97
    assert cfg["components"]["compressor"]["pressure_ratio"] == 15
    assert cfg["fuelProperties"]["calorific"] == 43e6


# ===========================================================================
# Validation of student inputs
# ===========================================================================
def mutate(engine, fn):
    cfg = copy.deepcopy(PRESETS[engine])
    fn(cfg)
    return cfg


def setp(path, value):
    def fn(cfg):
        t = cfg
        for k in path[:-1]:
            t = t.setdefault(k, {})
        t[path[-1]] = value
    return fn


def delp(path):
    def fn(cfg):
        t = cfg
        for k in path[:-1]:
            t = t[k]
        del t[path[-1]]
    return fn


def both(*fns):
    def fn(cfg):
        for f in fns:
            f(cfg)
    return fn


A, CMP = "airProperties", "components"
CASES = [
    # (engine, mutation, expected level, expected path)
    ("turbojet", setp([A, "temperature"], -50), "error", [A, "temperature"]),
    ("turbojet", setp([A, "temperature"], 25), "error", [A, "temperature"]),
    ("turbojet", setp([A, "temperature"], 340), "warning", [A, "temperature"]),
    ("turbojet", setp([A, "pressure"], 26.4), "error", [A, "pressure"]),
    ("turbojet", setp([A, "pressure"], 0), "error", [A, "pressure"]),
    ("turbojet", setp([A, "density"], 1.225), "warning", [A, "density"]),
    ("turbojet", setp([A, "density"], -1), "error", [A, "density"]),
    ("turbojet", delp([A, "density"]), "error", [A, "density"]),
    ("turbojet", setp([CMP, "intake", "mach"], 0), "error", [CMP, "intake", "mach"]),
    ("turbojet", setp([CMP, "intake", "mach"], 1.6), "warning", [CMP, "intake", "mach"]),
    ("turbojet", setp([CMP, "intake", "mach"], 4), "error", [CMP, "intake", "mach"]),
    ("turbojet", setp([CMP, "intake", "Phi"], 0), "error", [CMP, "intake", "Phi"]),
    ("turbojet", setp([CMP, "intake", "Phi"], 6), "warning", [CMP, "intake", "Phi"]),
    ("turbojet", setp([CMP, "intake", "efficiency"], 1.05), "error", [CMP, "intake", "efficiency"]),
    ("turbojet", setp([CMP, "intake", "efficiency"], 0.7), "warning", [CMP, "intake", "efficiency"]),
    ("turbojet", setp([CMP, "compressor", "efficiency"], 1.2), "error", [CMP, "compressor", "efficiency"]),
    ("turbojet", setp([CMP, "compressor", "efficiency"], 0), "error", [CMP, "compressor", "efficiency"]),
    ("turbojet", setp([CMP, "compressor", "efficiency"], 0.5), "warning", [CMP, "compressor", "efficiency"]),
    ("turbojet", setp([CMP, "compressor", "efficiency"], 88), "error", [CMP, "compressor", "efficiency"]),
    ("turbojet", setp([CMP, "compressor", "mechanical_efficiency"], 0.8), "warning", [CMP, "compressor", "mechanical_efficiency"]),
    ("turbojet", setp([CMP, "compressor", "pressure_ratio"], 0.8), "error", [CMP, "compressor", "pressure_ratio"]),
    ("turbojet", setp([CMP, "compressor", "pressure_ratio"], 1), "warning", [CMP, "compressor", "pressure_ratio"]),
    ("turbojet", setp([CMP, "compressor", "pressure_ratio"], 80), "warning", [CMP, "compressor", "pressure_ratio"]),
    ("turbojet", delp([CMP, "compressor", "pressure_ratio"]), "error", [CMP, "compressor", "pressure_ratio"]),
    ("turbojet", setp([CMP, "compressor", "pressure_ratio"], "15"), "error", [CMP, "compressor", "pressure_ratio"]),
    ("turbojet", setp([CMP, "compressor", "pressure_ratio"], float("nan")), "error", [CMP, "compressor", "pressure_ratio"]),
    ("turbojet", setp([CMP, "compressor", "presure_ratio"], 15), "error", [CMP, "compressor", "presure_ratio"]),
    ("turbojet", setp([CMP, "combustor", "outlet_temperature"], 500), "error", [CMP, "combustor", "outlet_temperature"]),
    ("turbojet", setp([CMP, "combustor", "outlet_temperature"], 2300), "warning", [CMP, "combustor", "outlet_temperature"]),
    ("turbojet", setp([CMP, "combustor", "outlet_temperature"], 40000), "error", [CMP, "combustor", "outlet_temperature"]),
    ("turbojet", setp([CMP, "combustor", "outlet_temperature"], 850), "warning", [CMP, "combustor", "outlet_temperature"]),
    ("turbojet", setp([CMP, "combustor", "fuel_ratio"], 0.02), "warning", [CMP, "combustor", "fuel_ratio"]),
    ("turbojet", delp([CMP, "combustor", "outlet_temperature"]), "error", [CMP, "combustor"]),
    ("turbojet", both(delp([CMP, "combustor", "outlet_temperature"]), setp([CMP, "combustor", "fuel_ratio"], 0)),
     "error", [CMP, "combustor", "fuel_ratio"]),
    ("turbojet", both(delp([CMP, "combustor", "outlet_temperature"]), setp([CMP, "combustor", "fuel_ratio"], 0.09)),
     "warning", [CMP, "combustor", "fuel_ratio"]),
    ("turbojet", both(delp([CMP, "combustor", "outlet_temperature"]), setp([CMP, "combustor", "fuel_ratio"], 0.06)),
     "warning", [CMP, "combustor", "fuel_ratio"]),     # TIT beyond material limits
    ("turbojet", setp([CMP, "combustor", "efficiency"], 0.7), "warning", [CMP, "combustor", "efficiency"]),
    ("turbojet", setp([CMP, "turbine", "efficiency"], 1.1), "error", [CMP, "turbine", "efficiency"]),
    ("turbojet", setp([CMP, "nozzle", "efficiency"], 0.4), "warning", [CMP, "nozzle", "efficiency"]),
    ("turbojet", setp([CMP, "nozzle", "onlyConvergent"], "yes"), "error", [CMP, "nozzle", "onlyConvergent"]),
    ("turbojet", delp([CMP, "turbine"]), "error", [CMP, "turbine"]),
    ("turbojet", setp([CMP, "fan"], {"pressure_ratio": 2}), "warning", [CMP, "fan"]),
    ("turbojet", setp([CMP, "postCombustor", "fuel_ratio"], -0.01), "error", [CMP, "postCombustor", "fuel_ratio"]),
    ("turbojet", setp([CMP, "postCombustor", "fuel_ratio"], 0.05), "warning", [CMP, "postCombustor", "fuel_ratio"]),
    ("turbojet", both(delp([CMP, "postCombustor", "fuel_ratio"]), setp([CMP, "postCombustor", "outlet_temperature"], 1000)),
     "error", [CMP, "postCombustor", "outlet_temperature"]),
    ("turbojet", both(delp([CMP, "postCombustor", "fuel_ratio"]), setp([CMP, "postCombustor", "outlet_temperature"], 2600)),
     "warning", [CMP, "postCombustor", "outlet_temperature"]),
    ("turbojet", setp(["postcombustionProperties", "gamma"], 0.9), "error", ["postcombustionProperties", "gamma"]),
    ("turbojet", setp(["hotGasProperties", "cp"], 200), "error", ["hotGasProperties", "cp"]),
    ("turbojet", setp(["hotGasProperties", "cp"], 1400), "warning", ["hotGasProperties", "cp"]),
    ("turbojet", setp([A, "gamma"], 1.6), "warning", [A, "gamma"]),
    ("turbojet", setp(["fuelProperties", "calorific"], 43), "error", ["fuelProperties", "calorific"]),
    ("turbojet", setp(["fuelProperties", "calorific"], 10e6), "warning", ["fuelProperties", "calorific"]),
    ("turbojet", setp(["fuelProperties", "calorific"], -1), "error", ["fuelProperties", "calorific"]),
    ("turbojet", setp(["flightConditions", "altitude_km"], 35), "warning", ["flightConditions", "altitude_km"]),
    ("turbojet", setp(["mySection"], {"a": 1}), "warning", ["mySection"]),
    ("turbojet", setp(["engineType"], "ramjet"), "error", ["engineType"]),
    ("turbojet", both(setp([CMP, "compressor", "pressure_ratio"], 40), setp([CMP, "combustor", "outlet_temperature"], 820),
                      delp([CMP, "postCombustor"])), "error", [CMP, "combustor"]),   # turbine expands below ambient
    ("turbofan_SF", delp([CMP, "fan", "BPR"]), "error", [CMP, "fan", "BPR"]),
    ("turbofan_SF", setp([CMP, "fan", "BPR"], -1), "error", [CMP, "fan", "BPR"]),
    ("turbofan_SF", setp([CMP, "fan", "BPR"], 25), "warning", [CMP, "fan", "BPR"]),
    ("turbofan_SF", setp([CMP, "fan", "pressure_ratio"], 0.9), "error", [CMP, "fan", "pressure_ratio"]),
    ("turbofan_SF", setp([CMP, "fan", "pressure_ratio"], 5), "warning", [CMP, "fan", "pressure_ratio"]),
    ("turbofan_SF", setp([CMP, "nozzleMain", "onlyConvergent"], True), "warning", [CMP, "nozzleMain", "onlyConvergent"]),
    ("turbofan_SF", setp([CMP, "postCombustor"], {"fuel_ratio": 0.01}), "warning", [CMP, "postCombustor"]),
    ("turbofan_SF", setp([CMP, "compressor", "pressure_ratio"], 60), "warning", [CMP, "compressor", "pressure_ratio"]),
    ("turbofan_SF", setp([CMP, "fan", "BPR"], 14), "error", []),    # LP turbine cannot drive such a fan
    ("turbofan_AF", setp([CMP, "fan", "pressure_ratio"], 1.0), "error", [CMP, "fan", "pressure_ratio"]),
    ("turbofan_AF", setp([CMP, "fan", "pressure_ratio"], 6), "error", [CMP, "fan", "pressure_ratio"]),     # BPR < 0
    ("turbofan_AF", setp([CMP, "fan", "BPR"], 3), "info", [CMP, "fan", "BPR"]),
    ("turbofan_AF", setp([CMP, "combustor", "fuel_ratio"], 0.006), "error", [CMP, "combustor"]),
    ("turboprop", setp([CMP, "propeller", "alpha_power"], 1.2), "error", [CMP, "propeller", "alpha_power"]),
    ("turboprop", setp([CMP, "propeller", "alpha_power"], 0), "error", [CMP, "propeller", "alpha_power"]),
    ("turboprop", setp([CMP, "propeller", "alpha_power"], 1), "info", [CMP, "propeller", "alpha_power"]),
    ("turboprop", setp([CMP, "propeller", "Phi"], 0), "error", [CMP, "propeller", "Phi"]),
    ("turboprop", setp([CMP, "propeller", "Phi"], 0.5), "warning", [CMP, "propeller", "Phi"]),
    ("turboprop", setp([CMP, "propeller", "gearbox_efficiency"], 1.5), "error", [CMP, "propeller", "gearbox_efficiency"]),
    ("turboprop", setp([CMP, "intake", "mach"], 0.1), "warning", [CMP, "intake", "mach"]),
    ("turboprop", setp([CMP, "intake", "mach"], 0.85), "warning", [CMP, "intake", "mach"]),
    ("turboprop", delp([CMP, "propeller"]), "error", [CMP, "propeller"]),
]


@pytest.mark.parametrize("engine, fn, level, path", CASES, ids=[f"{c[0]}-{i}" for i, c in enumerate(CASES)])
def test_validation_flags_wrong_inputs(engine, fn, level, path):
    cfg = mutate(engine, fn)
    res, issues = evaluate(cfg)
    matching = [i for i in issues if i["level"] == level and i["path"][:len(path)] == path]
    assert matching, f"expected a {level} on {path}, got {issues}"
    if level == "error":
        assert res is None
    for i in issues:
        assert i["message"] and i["level"] in ("error", "warning", "info")


def test_negative_thrust_is_flagged():
    # a fan that does not compress: the huge bypass flow leaves slower than it entered
    cfg = copy.deepcopy(PRESETS["turbofan_SF"])
    cfg["components"]["fan"].update(pressure_ratio=1.0, BPR=15)
    cfg["components"]["intake"]["efficiency"] = 0.9
    cfg["components"]["compressor"]["pressure_ratio"] = 2
    cfg["components"]["combustor"]["outlet_temperature"] = 900
    res, issues = evaluate(cfg)
    assert res is not None and res["performance"]["thrust"] < 0
    assert any(i["level"] == "warning" and "thrust" in i["message"].lower() for i in issues), issues


def test_unchoked_convergent_nozzle_is_reported():
    cfg = copy.deepcopy(PRESETS["turbojet"])
    cfg["components"].pop("postCombustor")
    cfg["components"]["nozzle"]["onlyConvergent"] = True
    cfg["components"]["compressor"]["pressure_ratio"] = 1.5
    cfg["components"]["combustor"]["outlet_temperature"] = 1100
    cfg["components"]["intake"]["mach"] = 0.3
    res, issues = evaluate(cfg)
    assert res is not None
    assert any(i["level"] == "info" and "not choked" in i["message"] for i in issues)


@pytest.mark.parametrize("bad", [None, [], "turbojet", 42, {}, {"engineType": "turbojet"},
                                 {"engineType": "turbojet", "components": []},
                                 {"engineType": "turbojet", "components": {}, "airProperties": 5}])
def test_malformed_configs_give_errors(bad):
    issues = validate_inputs(bad)
    assert issues.has_errors


# ===========================================================================
# Exam text
# ===========================================================================
def variants():
    for engine in ENGINES:
        base = PRESETS[engine]
        yield engine, base
        alt = copy.deepcopy(base)
        comb = alt["components"]["combustor"]
        if "outlet_temperature" in comb:
            comb["fuel_ratio"] = 0.02
            del comb["outlet_temperature"]
        else:
            comb["outlet_temperature"] = 1500
            del comb["fuel_ratio"]
        yield engine + "-mode", alt
        if engine in ("turbojet", "turbofan_AF"):
            ab = copy.deepcopy(base)
            if "postCombustor" in ab["components"]:
                del ab["components"]["postCombustor"]
            else:
                ab["components"]["postCombustor"] = {"outlet_temperature": 2000, "efficiency": 0.95, "mechanical_efficiency": 0.95}
                ab["postcombustionProperties"] = {"gamma": 1.3, "cp": 1243, "R": 286.6}
            yield engine + "-ab", ab
        if engine == "turboprop":
            opt = copy.deepcopy(base)
            del opt["components"]["propeller"]["alpha_power"]
            yield engine + "-optimal", opt


@pytest.mark.parametrize("name, cfg", list(variants()), ids=[v[0] for v in variants()])
def test_exam_text_for_every_variant(name, cfg):
    text, data = generate_exercise_text(cfg), generate_data_section(cfg)
    assert str(cfg["components"]["intake"]["mach"]).replace(".", ",") in text
    assert "Rendimenti" in data
    assert ("post-combustore" in text) == ("postCombustor" in cfg["components"])


# ===========================================================================
# GUI server API
# ===========================================================================
flask = pytest.importorskip("flask")


@pytest.fixture(scope="module")
def client():
    from gui.server import app
    return app.test_client()


def all_finite(obj):
    if isinstance(obj, dict):
        return all(all_finite(v) for v in obj.values())
    if isinstance(obj, list):
        return all(all_finite(v) for v in obj)
    if isinstance(obj, float):
        return math.isfinite(obj)
    return True


@pytest.mark.parametrize("engine", ENGINES)
def test_api_runs_presets(client, engine):
    r = client.post("/api/run", json=PRESETS[engine]).get_json()
    assert r["ok"] and all_finite(r["results"])
    stations = r["results"]["stations"]
    assert stations[0]["name"] == "Ambient" and stations[0]["entropy"] == 0
    assert r["exam"]["text"] and "Rendimenti" in r["exam"]["data"]


@pytest.mark.parametrize("payload", [None, [], "x", 1, {}, {"engineType": "turbojet"}, {"engineType": "nope", "components": {}}])
def test_api_rejects_garbage(client, payload):
    resp = client.post("/api/run", json=payload)
    assert resp.status_code == 200
    r = resp.get_json()
    assert r["ok"] is False and r["error"]


def test_api_fuzz_never_crashes(client):
    """absurd values everywhere: always a clean answer, never NaN/inf in the results"""
    rng = random.Random(7)
    pool = [0, -1, 1e-9, 0.5, 1, 1.0001, 2, 1e3, 1e9, -1e9, float("inf"), float("nan"), "abc", None, True]
    n_ok = 0
    for i in range(400):
        engine = ENGINES[i % 4]
        cfg = copy.deepcopy(PRESETS[engine])
        leaves = [(sec, None, k) for sec, v in cfg.items() if isinstance(v, dict) and sec != "components" for k in v] + \
                 [("components", c, k) for c, v in cfg["components"].items() for k in v]
        for sec, comp, key in rng.sample(leaves, k=rng.randint(1, 3)):
            target = cfg[sec] if comp is None else cfg[sec][comp]
            target[key] = rng.choice(pool) if rng.random() < 0.5 else target[key] * rng.uniform(0.2, 3) \
                if isinstance(target[key], (int, float)) and not isinstance(target[key], bool) else rng.choice(pool)
        body = __import__("json").dumps(cfg, allow_nan=True)
        resp = client.post("/api/run", data=body, content_type="application/json")
        assert resp.status_code == 200, cfg
        r = resp.get_json()
        if r["ok"]:
            n_ok += 1
            assert all_finite(r["results"]), cfg
            assert r["results"]["performance"]["thermal"] < 1
        else:
            assert r["error"]
    assert n_ok > 20


@pytest.mark.parametrize("engine", ENGINES)
def test_api_export_parse_roundtrip(client, engine):
    text = client.post("/api/export", json=PRESETS[engine]).get_json()["text"]
    back = client.post("/api/parse", json={"text": text}).get_json()
    assert back["ok"] and back["config"] == PRESETS[engine]


def test_api_parse_rejects_bad_files(client):
    for text in ["", "hello", "engineType ramjet;", "engineType turbojet;\ncomponents\n{\n}\n}\n"]:
        r = client.post("/api/parse", json={"text": text}).get_json()
        assert r["ok"] is False


def test_api_sweep_skips_non_physical_points(client):
    values = [0.5, 1, 5, 15, 30, 200]
    r = client.post("/api/sweep", json={"config": PRESETS["turbojet"], "path": ["components", "compressor", "pressure_ratio"],
                                        "values": values}).get_json()
    pts = r["points"]
    assert [p["x"] for p in pts] == values
    assert "error" in pts[0] and pts[0].get("thrust") is None          # β < 1
    assert pts[2]["thrust"] > 0 and pts[3]["thrust"] > 0
    assert all(all_finite(p) for p in pts)


def test_api_isa(client):
    sl = client.get("/api/isa?altitude_km=0").get_json()
    assert math.isclose(sl["temperature"], 288.15) and math.isclose(sl["pressure"], 101325) \
        and math.isclose(sl["density"], 1.225, rel_tol=1e-3)
    tp = client.get("/api/isa?altitude_km=11").get_json()
    assert math.isclose(tp["temperature"], 216.65) and math.isclose(tp["pressure"], 22632, rel_tol=1e-3)
    st = client.get("/api/isa?altitude_km=15").get_json()
    assert math.isclose(st["temperature"], 216.65) and math.isclose(st["pressure"], 12045, rel_tol=2e-3)
    assert client.get("/api/isa?altitude_km=abc").status_code == 400
    # ISA 1976 at geopotential altitude: 30 km 1171.9 Pa, 226.65 K; 50 km 75.94 Pa, 270.65 K
    up = client.get("/api/isa?altitude_km=30").get_json()
    assert math.isclose(up["temperature"], 226.65, abs_tol=1e-6) and math.isclose(up["pressure"], 1171.9, rel_tol=1e-3)
    hi = client.get("/api/isa?altitude_km=50").get_json()
    assert math.isclose(hi["temperature"], 270.65, abs_tol=1e-6) and math.isclose(hi["pressure"], 75.94, rel_tol=1e-3)
    assert client.get("/api/isa?altitude_km=90").status_code == 400


def test_api_entropy_consistent_with_station_states(client):
    r = client.post("/api/run", json=PRESETS["turbofan_SF"]).get_json()["results"]
    st = {s["name"]: s for s in r["stations"]}
    air = r["gases"]["air"]
    s_fan = air["cp_s"] * math.log(st["Fan"]["temperature"] / st["Ambient"]["temperature"]) \
        - air["R"] * math.log(st["Fan"]["pressure"] / st["Ambient"]["pressure"])
    assert math.isclose(st["Fan"]["entropy"], s_fan, rel_tol=1e-9)


def test_cd_nozzle_area_ratio_pressure_thrust():
    """convergent-divergent nozzle of given area ratio: the exit pressure is not ambient,
    and the thrust must include the pressure term (p_e - p_amb) A_e"""
    c = copy.deepcopy(PRESETS["turbojet"])
    c["components"]["nozzle"]["area_ratio"] = 1.5
    res = solve(c)
    s_e = station(res, "Nozzle")
    p_e, T_e = s_e["pressure"], s_e["temperature"]
    p0 = c["airProperties"]["pressure"]
    assert not math.isclose(p_e, p0, rel_tol=1e-3)
    g = {**HOT, **c.get("postcombustionProperties", {})} if "postCombustor" in c["components"] else HOT
    u_e = res["mainNozzle"]["velocity"]
    perf = res["performance"]
    m_air = res["mass_flow_main"] + res["mass_flow_secondary"]
    mf = perf["TSFC"] * perf["thrust"]
    m_e = m_air + mf
    area = m_e * g["R"] * T_e / (p_e * u_e)
    expected = m_e * u_e + (p_e - p0) * area - m_air * res["inlet_velocity"]
    assert math.isclose(perf["thrust"], expected, rel_tol=1e-9)
