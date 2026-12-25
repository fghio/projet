"""
ProJet test-suite for rockets (endoreactors).

As in test_projet.py the physics tests re-derive every equation from the station
data returned by the solver: closed-form ideal-rocket results (c*, throat state,
area-Mach relation, thrust coefficient), sizing round-trips and optimum expansion.
Validation tests check that wrong inputs and non-physical nozzles are reported.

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
from gui.validation import validate_inputs, diagnose
from src.components.nozzle import Nozzle
from src.write.exerciseText import generate_exercise_text, generate_data_section

G0 = 9.80665


def load_preset():
    with open(os.path.join(ROOT, "etc", "inputs", "input_idealRocket")) as f:
        return parse_openfoam_style(f.read())


PRESET = load_preset()


def solve(config):
    with redirect_stdout(io.StringIO()), np.errstate(all="ignore"):
        return run_engine(copy.deepcopy(config))


def evaluate(config):
    res, _, issues = diagnose(config, lambda c: (solve(c), ""))
    return res, issues


def station(res, name):
    return next(s for s in res["stations"] if s["name"] == name)


def close(a, b, rel=1e-9):
    return math.isclose(a, b, rel_tol=rel, abs_tol=1e-9 * max(1.0, abs(b)))


def variant(**changes):
    """preset with changes given as section__key=value (None removes the key)"""
    cfg = copy.deepcopy(PRESET)
    for path, value in changes.items():
        keys = path.split("__")
        target = cfg
        for k in keys[:-1]:
            target = target.setdefault(k, {})
        if value is None:
            target.pop(keys[-1], None)
        else:
            target[keys[-1]] = value
    return cfg


def area_function(M, g):
    return 1 / M * (2 / (g + 1) * (1 + (g - 1) / 2 * M ** 2)) ** ((g + 1) / (2 * (g - 1)))


def ideal_CF(g, pe_pc, pa_pc, eps):
    """textbook thrust coefficient of an ideal rocket"""
    momentum = math.sqrt(2 * g ** 2 / (g - 1) * (2 / (g + 1)) ** ((g + 1) / (g - 1)) * (1 - pe_pc ** ((g - 1) / g)))
    return momentum + (pe_pc - pa_pc) * eps


def check_physics(config, res):
    """Assert all the ideal-rocket equations on a solved case."""
    C, N = config["components"]["chamber"], config["components"]["nozzle"]
    g, R = config["hotGasProperties"]["gamma"], config["hotGasProperties"]["R"]
    cp = config["hotGasProperties"].get("cp", g * R / (g - 1))
    eta = N.get("efficiency", 1.0)
    p_a = config.get("ambientProperties", {}).get("pressure", 0)
    p_c, T_c = C["pressure"], C["temperature"]
    perf, noz, geo = res["performance"], res["mainNozzle"], res["geometry"]

    def eq(a, b, what, rel=1e-9):
        assert close(a, b, rel), f"{what}: {a} != {b}"

    # chamber and throat
    c_star = math.sqrt(g * R * T_c) / (g * math.sqrt((2 / (g + 1)) ** ((g + 1) / (g - 1))))
    eq(perf["c_star"], c_star, "c*")
    chamber, throat, exit_ = station(res, "Chamber"), station(res, "Throat"), station(res, "Nozzle exit")
    eq(chamber["pressure"], p_c, "chamber pressure")
    eq(throat["temperature"], 2 * T_c / (g + 1), "throat temperature")
    eq(throat["pressure"], p_c * (2 / (g + 1)) ** (g / (g - 1)), "throat pressure")

    # nozzle exit
    p_e = exit_["pressure"]
    if "area_ratio" in N:
        eps = N["area_ratio"]
        M_is = math.sqrt(2 / (g - 1) * ((p_c / p_e) ** ((g - 1) / g) - 1))
        eq(area_function(M_is, g), eps, "area-Mach relation", rel=1e-7)
        assert M_is > 1, "supersonic branch"
    else:
        eq(p_e, p_a, "adapted nozzle exit pressure")
    T_is = T_c * (p_e / p_c) ** ((g - 1) / g)
    eq(exit_["temperature"], T_c - eta * (T_c - T_is), "nozzle efficiency")
    u_e = math.sqrt(2 * cp * (T_c - exit_["temperature"]))
    eq(noz["velocity"], u_e, "exit velocity")
    eq(noz["mach"], u_e / math.sqrt(g * R * exit_["temperature"]), "exit Mach")

    # sizing and thrust
    m, A_t, A_e = res["mass_flow"], geo["throat_area"], geo["exit_area"]
    eq(m * c_star, p_c * A_t, "choked throat mass flow")
    if "area_ratio" in N:
        eq(A_e / A_t, N["area_ratio"], "area ratio")
    else:
        eq(A_e, m * R * exit_["temperature"] / (p_e * u_e), "adapted exit area from continuity")
    eq(perf["thrust"], m * u_e + (p_e - p_a) * A_e, "thrust")
    eq(perf["thrust_vacuum"], m * u_e + p_e * A_e, "vacuum thrust")
    eq(perf["CF"], perf["thrust"] / (p_c * A_t), "thrust coefficient")
    eq(perf["effective_velocity"], perf["c_star"] * perf["CF"], "c = c* CF")
    eq(perf["Isp"], perf["thrust"] / (m * G0), "specific impulse")
    eq(perf["Isp_vacuum"], perf["thrust_vacuum"] / (m * G0), "vacuum specific impulse")
    eq(geo["throat_diameter"], math.sqrt(4 * A_t / math.pi), "throat diameter")
    if eta == 1:
        eq(perf["CF"], ideal_CF(g, p_e / p_c, p_a / p_c, A_e / A_t), "ideal C_F (closed form)")

    if "thrust" in C:
        eq(perf["thrust"], C["thrust"], "requested thrust")
    elif "mass_flow" in C:
        eq(m, C["mass_flow"], "requested mass flow")
    else:
        eq(geo["throat_diameter"], C["throat_diameter"], "requested throat diameter")

    if "mixture_ratio" in C:
        eq(res["mass_flow_oxidizer"] / res["mass_flow_fuel"], C["mixture_ratio"], "O/F")
        eq(res["mass_flow_oxidizer"] + res["mass_flow_fuel"], m, "propellant mass flow split")


def random_rocket(rng):
    g = rng.uniform(1.15, 1.3)
    cfg = {
        "engineType": "idealRocket",
        "ambientProperties": {"pressure": rng.choice([0, 101325, rng.uniform(1e3, 5e4)])},
        "hotGasProperties": {"gamma": g, "R": rng.uniform(300, 700)},
        "components": {
            "chamber": {"pressure": rng.uniform(2e6, 2e7), "temperature": rng.uniform(2500, 3700),
                        "mixture_ratio": rng.uniform(1.5, 6)},
            "nozzle": {"efficiency": rng.choice([1.0, rng.uniform(0.9, 1.0)]), "area_ratio": rng.uniform(3, 80)},
        },
    }
    sizing = rng.choice(["thrust", "mass_flow", "throat_diameter"])
    cfg["components"]["chamber"][sizing] = {"thrust": 5e5, "mass_flow": 150.0, "throat_diameter": 0.25}[sizing]
    return cfg


# ---------------------------------------------------------------------------
# Physics
# ---------------------------------------------------------------------------
def test_preset_satisfies_all_equations():
    res, issues = evaluate(PRESET)
    assert res is not None, issues
    check_physics(PRESET, res)


def test_preset_is_clean():
    _, issues = evaluate(PRESET)
    assert not [i for i in issues if i["level"] in ("error", "warning")], issues


def test_random_rockets_satisfy_all_equations():
    rng = random.Random(7)
    checked = 0
    for _ in range(300):
        cfg = random_rocket(rng)
        res, issues = evaluate(cfg)
        if res is None:
            continue
        check_physics(cfg, res)
        checked += 1
    assert checked > 150


@pytest.mark.parametrize("gamma, eps, mach", [(1.4, 2.0, 2.1972), (1.4, 4.0, 2.9402), (1.4, 10.0, 3.9226)])
def test_area_mach_supersonic_root(gamma, eps, mach):
    M = Nozzle.supersonicMach(eps, gamma)
    assert close(area_function(M, gamma), eps, rel=1e-10)
    assert math.isclose(M, mach, rel_tol=1e-4)


def test_adapted_nozzle():
    cfg = variant(components__nozzle__area_ratio=None, components__nozzle__efficiency=1.0)
    res, issues = evaluate(cfg)
    assert res is not None, issues
    check_physics(cfg, res)
    perf = res["performance"]
    assert res["mainNozzle"]["adapted"]
    assert close(perf["CF"], perf["effective_velocity"] / perf["c_star"])
    assert res["mainNozzle"]["area_ratio"] > 1


def test_adapted_expansion_maximises_thrust_coefficient():
    adapted, _ = evaluate(variant(components__nozzle__area_ratio=None, components__nozzle__efficiency=1.0))
    eps_opt = adapted["mainNozzle"]["area_ratio"]
    CF_opt = adapted["performance"]["CF"]
    for factor in (0.7, 0.95, 1.05, 1.4):
        res, _ = evaluate(variant(components__nozzle__area_ratio=eps_opt * factor, components__nozzle__efficiency=1.0))
        assert res["performance"]["CF"] < CF_opt
    res, _ = evaluate(variant(components__nozzle__area_ratio=eps_opt, components__nozzle__efficiency=1.0))
    assert close(res["performance"]["CF"], CF_opt, rel=1e-7)


@pytest.mark.parametrize("sizing", ["mass_flow", "throat_diameter"])
def test_sizing_modes_are_inverse(sizing):
    res, _ = evaluate(PRESET)
    value = {"mass_flow": res["mass_flow"], "throat_diameter": res["geometry"]["throat_diameter"]}[sizing]
    cfg = variant(components__chamber__thrust=None, **{f"components__chamber__{sizing}": value})
    other, issues = evaluate(cfg)
    assert other is not None, issues
    assert close(other["performance"]["thrust"], PRESET["components"]["chamber"]["thrust"], rel=1e-9)


def test_size_scaling():
    small, _ = evaluate(variant(components__chamber__thrust=1e5))
    large, _ = evaluate(variant(components__chamber__thrust=4e5))
    assert close(large["mass_flow"], 4 * small["mass_flow"])
    assert close(large["geometry"]["throat_diameter"], 2 * small["geometry"]["throat_diameter"])
    for key in ("Isp", "CF", "c_star"):
        assert close(large["performance"][key], small["performance"][key])


def test_vacuum_performance():
    cfg = variant(ambientProperties__pressure=0)
    res, issues = evaluate(cfg)
    assert res is not None, issues
    check_physics(cfg, res)
    perf = res["performance"]
    assert close(perf["thrust"], perf["thrust_vacuum"])
    assert close(perf["Isp"], perf["Isp_vacuum"])
    sea, _ = evaluate(PRESET)
    assert close(sea["performance"]["Isp_vacuum"], perf["Isp_vacuum"])
    assert sea["performance"]["Isp"] < perf["Isp"]


def test_isp_grows_with_area_ratio_in_vacuum():
    isp = [evaluate(variant(ambientProperties__pressure=0, components__nozzle__area_ratio=e))[0]["performance"]["Isp"]
           for e in (5, 20, 80, 200)]
    assert isp == sorted(isp)


def test_airbreathing_nozzle_unchanged_without_area_ratio():
    from src.fluids.air import Air
    from src.fluids.hotGas import HotGas
    nozzle = Nozzle(air=Air(pressure=50e3), hotGas=HotGas(), efficiency=0.95)
    p_e, _ = nozzle.evolve(1000.0, 200e3)
    assert p_e == 50e3


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
INPUT_ERRORS = [
    (dict(components__chamber__thrust=None), ["components", "chamber"]),
    (dict(components__chamber__mass_flow=100), ["components", "chamber", "mass_flow"]),
    (dict(components__chamber__pressure=70), ["components", "chamber", "pressure"]),
    (dict(components__chamber__temperature=-1), ["components", "chamber", "temperature"]),
    (dict(components__chamber__mixture_ratio=0), ["components", "chamber", "mixture_ratio"]),
    (dict(components__nozzle__area_ratio=0.8), ["components", "nozzle", "area_ratio"]),
    (dict(components__nozzle__efficiency=1.2), ["components", "nozzle", "efficiency"]),
    (dict(components__nozzle__area_ratio=None, ambientProperties__pressure=0), ["components", "nozzle", "area_ratio"]),
    (dict(ambientProperties__pressure=-1), ["ambientProperties", "pressure"]),
    (dict(hotGasProperties__gamma=None), ["hotGasProperties", "gamma"]),
    (dict(hotGasProperties__R=None), ["hotGasProperties", "R"]),
    (dict(hotGasProperties__gamma=0.9), ["hotGasProperties", "gamma"]),
    (dict(components__chamber__pressure=1.5e5), ["components", "chamber", "pressure"]),
    (dict(components__nozzle__onlyConvergent=True), ["components", "nozzle", "onlyConvergent"]),
    (dict(components__chamber__pressure="7 MPa"), ["components", "chamber", "pressure"]),
]


@pytest.mark.parametrize("changes, path", INPUT_ERRORS)
def test_validation_flags_wrong_inputs(changes, path):
    issues = validate_inputs(variant(**changes))
    assert any(i["level"] == "error" and i["path"] == path for i in issues), issues


@pytest.mark.parametrize("changes, path", [
    (dict(hotGasProperties__gamma=1.5), ["hotGasProperties", "gamma"]),
    (dict(hotGasProperties__cp=3000), ["hotGasProperties", "cp"]),
    (dict(components__chamber__temperature=5000), ["components", "chamber", "temperature"]),
    (dict(components__nozzle__area_ratio=500), ["components", "nozzle", "area_ratio"]),
    (dict(components__chamber__mixture_ratio=15), ["components", "chamber", "mixture_ratio"]),
])
def test_validation_warns_unusual_inputs(changes, path):
    issues = validate_inputs(variant(**changes))
    assert not issues.has_errors, issues
    assert any(i["level"] == "warning" and i["path"] == path for i in issues), issues


def test_shock_inside_nozzle_is_an_error():
    res, issues = evaluate(variant(components__chamber__pressure=1e6, components__nozzle__area_ratio=60))
    assert res is None
    assert any(i["level"] == "error" and i["path"] == ["components", "nozzle", "area_ratio"] for i in issues)


def test_flow_separation_is_warned():
    res, issues = evaluate(variant(components__chamber__pressure=3e6, components__nozzle__area_ratio=20))
    assert res is not None
    assert any(i["level"] == "warning" and "Summerfield" in i["message"] for i in issues), issues


def test_under_and_over_expansion_are_reported():
    _, over = evaluate(PRESET)
    assert any("over-expanded" in i["message"] for i in over)
    _, under = evaluate(variant(components__nozzle__area_ratio=4))
    assert any("under-expanded" in i["message"] for i in under)


def test_airbreathing_validation_rejects_area_ratio():
    from test_projet import PRESETS
    cfg = copy.deepcopy(PRESETS["turbojet"])
    cfg["components"]["nozzle"]["area_ratio"] = 2
    assert validate_inputs(cfg).has_errors


# ---------------------------------------------------------------------------
# Exam text and CLI
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("changes", [
    {},
    dict(components__nozzle__area_ratio=None),
    dict(ambientProperties__pressure=0, flightConditions=None),
    dict(components__chamber__thrust=None, components__chamber__mass_flow=200, components__chamber__mixture_ratio=None),
    dict(components__chamber__thrust=None, components__chamber__throat_diameter=0.3),
])
def test_exam_text_for_every_variant(changes):
    cfg = variant(**changes)
    text = generate_exercise_text(cfg)
    data = generate_data_section(cfg)
    assert "endoreattore" in text and "pc =" in data
    assert ("scarica nel vuoto" in text) == (cfg.get("ambientProperties", {}).get("pressure", 0) == 0)


def test_cli_prints_the_rocket_results():
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        res = run_engine(copy.deepcopy(PRESET))
    out = buffer.getvalue()
    assert "Engine Type = idealRocket" in out
    assert f"{res['performance']['Isp']:.2f} s" in out


# ---------------------------------------------------------------------------
# GUI server API
# ---------------------------------------------------------------------------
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


def test_api_lists_the_rocket_preset(client):
    assert client.get("/api/presets").get_json()["idealRocket"] == PRESET


@pytest.mark.parametrize("changes", [{}, dict(ambientProperties__pressure=0), dict(components__nozzle__area_ratio=None)])
def test_api_runs_rockets(client, changes):
    cfg = variant(**changes)
    r = client.post("/api/run", json=cfg).get_json()
    assert r["ok"] and all_finite(r["results"]), r.get("error")
    st = {s["name"]: s for s in r["results"]["stations"]}
    assert list(st) == ["Chamber", "Throat", "Nozzle exit"]
    assert st["Chamber"]["entropy"] == 0 and st["Chamber"]["parent"] is None
    assert math.isclose(st["Throat"]["entropy"], 0, abs_tol=1e-9)          # isentropic convergent
    gas = r["results"]["gases"]["hot"]
    assert math.isclose(gas["cp"], gas["gamma"] * gas["R"] / (gas["gamma"] - 1))
    s_exit = gas["cp_s"] * math.log(st["Nozzle exit"]["temperature"] / st["Chamber"]["temperature"]) \
        - gas["R"] * math.log(st["Nozzle exit"]["pressure"] / st["Chamber"]["pressure"])
    assert math.isclose(st["Nozzle exit"]["entropy"], s_exit, rel_tol=1e-9)
    assert "endoreattore" in r["exam"]["text"]


def test_api_rocket_export_parse_roundtrip(client):
    text = client.post("/api/export", json=PRESET).get_json()["text"]
    back = client.post("/api/parse", json={"text": text}).get_json()
    assert back["ok"] and back["config"] == PRESET


def test_api_rocket_sweep(client):
    values = [0.5, 2, 16, 40, 400]
    r = client.post("/api/sweep", json={"config": PRESET, "path": ["components", "nozzle", "area_ratio"],
                                        "values": values}).get_json()
    pts = r["points"]
    assert [p["x"] for p in pts] == values
    assert "error" in pts[0]                                              # ε < 1
    assert "error" in pts[-1]                                             # shock inside the nozzle
    for p in pts[1:4]:
        assert {"thrust", "Isp", "Isp_vacuum", "CF", "CF_vacuum", "mach", "mass_flow"} <= set(p) and all_finite(p)


def test_api_rocket_fuzz_never_crashes(client):
    rng = random.Random(11)
    pool = [0, -1, 1e-9, 0.5, 1, 1.0001, 2, 1e3, 1e9, -1e9, float("inf"), float("nan"), "abc", None, True]
    n_ok = 0
    for _ in range(300):
        cfg = copy.deepcopy(PRESET)
        leaves = [(sec, None, k) for sec, v in cfg.items() if isinstance(v, dict) and sec != "components" for k in v] + \
                 [("components", c, k) for c, v in cfg["components"].items() for k in v]
        for sec, comp, key in rng.sample(leaves, k=rng.randint(1, 3)):
            target = cfg[sec] if comp is None else cfg[sec][comp]
            v = target[key]
            target[key] = v * rng.uniform(0.2, 3) if rng.random() < 0.5 and isinstance(v, (int, float)) else rng.choice(pool)
        body = __import__("json").dumps(cfg, allow_nan=True)
        resp = client.post("/api/run", data=body, content_type="application/json")
        assert resp.status_code == 200, cfg
        r = resp.get_json()
        if r["ok"]:
            n_ok += 1
            assert all_finite(r["results"]), cfg
        else:
            assert r["error"]
    assert n_ok > 20
