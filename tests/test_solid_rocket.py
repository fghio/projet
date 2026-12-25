"""
ProJet test-suite for solid rocket motors (BATES grain, quasi-steady ballistics).

Every point of the burn history is re-derived independently of the solver: BATES burn
area, Kn, equilibrium pressure from the Saint-Robert law, mass balance, thrust from the
ideal-rocket relations. The time integral and the integral quantities are checked against
an independent finer integration and against closed forms (n = 0, scaling, mass).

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
from src.write.exerciseText import generate_exercise_text, generate_data_section

G0 = 9.80665


def load_preset():
    with open(os.path.join(ROOT, "etc", "inputs", "input_solidRocket")) as f:
        return parse_openfoam_style(f.read())


PRESET = load_preset()


def solve(config):
    with redirect_stdout(io.StringIO()), np.errstate(all="ignore"):
        return run_engine(copy.deepcopy(config))


def evaluate(config):
    res, _, issues = diagnose(config, lambda c: (solve(c), ""))
    return res, issues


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


def close(a, b, rel=1e-9):
    return math.isclose(a, b, rel_tol=rel, abs_tol=1e-12 * max(1.0, abs(b)))


class Model:
    """independent implementation of the textbook relations"""

    def __init__(self, config):
        P, G = config["propellantProperties"], config["components"]["grain"]
        N = config["components"]["nozzle"]
        gas = config["hotGasProperties"]
        self.g, self.R = gas["gamma"], gas["R"]
        self.cp = gas.get("cp", self.g * self.R / (self.g - 1))
        self.rho, self.Tc = P["density"], P["flame_temperature"]
        self.a = P["burn_rate_coefficient"] * 1e-3 * (1e-6) ** P["burn_rate_exponent"]   # r[m/s] = a p[Pa]^n
        self.n = P["burn_rate_exponent"]
        self.N, self.D, self.d0, self.L0 = G["segments"], G["outer_diameter"], G["core_diameter"], G["segment_length"]
        self.ends = not G.get("inhibited_ends", False)
        self.At = math.pi * N["throat_diameter"] ** 2 / 4
        self.eps, self.eta = N["area_ratio"], N.get("efficiency", 1.0)
        self.pa = config.get("ambientProperties", {}).get("pressure", 0)
        g = self.g
        self.c_star = math.sqrt(self.R * self.Tc / g) * ((g + 1) / 2) ** ((g + 1) / (2 * (g - 1)))
        # exit pressure ratio from the area-Mach relation (independent Newton iteration)
        f = lambda M: 1 / M * (2 / (g + 1) * (1 + (g - 1) / 2 * M * M)) ** ((g + 1) / (2 * (g - 1))) - self.eps  # noqa: E731
        M = 3.0
        for _ in range(100):
            h = 1e-7
            M -= f(M) / ((f(M + h) - f(M - h)) / (2 * h))
        self.Me = M
        self.pe_pc = (1 + (g - 1) / 2 * M * M) ** (-g / (g - 1))

    def web(self):
        radial = (self.D - self.d0) / 2
        return min(radial, self.L0 / 2) if self.ends else radial

    def burn_area(self, x):
        d = self.d0 + 2 * x
        L = self.L0 - 2 * x if self.ends else self.L0
        A = math.pi * d * L
        if self.ends:
            A += 2 * math.pi / 4 * (self.D ** 2 - d ** 2)
        return self.N * A

    def pressure(self, x):
        return (self.a * self.rho * self.c_star * self.burn_area(x) / self.At) ** (1 / (1 - self.n))

    def rate(self, x):
        return self.a * self.pressure(x) ** self.n

    def thrust(self, x):
        pc = self.pressure(x)
        pe = self.pe_pc * pc
        Te = self.Tc - self.eta * (self.Tc - self.Tc * self.pe_pc ** ((self.g - 1) / self.g))
        ue = math.sqrt(2 * self.cp * (self.Tc - Te))
        m = pc * self.At / self.c_star
        return m * ue + (pe - self.pa) * self.eps * self.At

    def integrals(self, points=20001):
        """Simpson's rule over the web: t_b, total impulse, mean pressure"""
        xs = np.linspace(0, self.web(), points)
        w = np.ones(points)
        w[1:-1:2], w[2:-1:2] = 4, 2
        h = xs[1] - xs[0]
        simpson = lambda y: h / 3 * np.sum(w * y)  # noqa: E731
        inv_r = np.array([1 / self.rate(x) for x in xs])
        tb = simpson(inv_r)
        It = simpson(np.array([self.thrust(x) for x in xs]) * inv_r)
        p_mean = simpson(np.array([self.pressure(x) for x in xs]) * inv_r) / tb
        return tb, It, p_mean

    def mass(self):
        return self.rho * self.N * math.pi / 4 * (self.D ** 2 - self.d0 ** 2) * self.L0


def check_history(config, res):
    m = Model(config)
    h = res["burn"]["history"]
    assert close(h["web"][-1], m.web())
    for i, x in enumerate(h["web"]):
        assert close(h["burn_area"][i], m.burn_area(x)), "burn area"
        assert close(h["Kn"][i], m.burn_area(x) / m.At), "Kn"
        assert close(h["pressure"][i], m.pressure(x)), "equilibrium pressure"
        assert close(h["burn_rate"][i], m.rate(x)), "burn rate"
        # mass balance: generated = discharged through the choked throat
        assert close(m.rho * h["burn_rate"][i] * h["burn_area"][i], h["pressure"][i] * m.At / m.c_star), "mass balance"
        assert close(h["mass_flow"][i], h["pressure"][i] * m.At / m.c_star), "mass flow"
        assert close(h["exit_pressure"][i], m.pe_pc * h["pressure"][i], rel=1e-7), "exit pressure"
        assert close(h["thrust"][i], m.thrust(x), rel=1e-7), "thrust"
    t = h["time"]
    assert t[0] == 0 and all(b > a for a, b in zip(t, t[1:]))
    return m


def test_preset_burn_history():
    res, issues = evaluate(PRESET)
    assert res is not None, issues
    check_history(PRESET, res)


def test_preset_is_clean():
    _, issues = evaluate(PRESET)
    assert not [i for i in issues if i["level"] in ("error", "warning")], issues


def test_integrals_match_a_finer_independent_integration():
    res, _ = evaluate(PRESET)
    tb, It, p_mean = Model(PRESET).integrals()
    burn = res["burn"]
    assert close(burn["burn_time"], tb, rel=1e-5)
    assert close(burn["total_impulse"], It, rel=1e-5)
    assert close(burn["average_pressure"], p_mean, rel=1e-5)
    assert close(burn["average_thrust"], burn["total_impulse"] / burn["burn_time"])


def test_propellant_mass_and_specific_impulse():
    res, _ = evaluate(PRESET)
    m = Model(PRESET)
    assert close(res["grain"]["propellant_mass"], m.mass())
    assert close(res["burn"]["burnt_mass"], m.mass(), rel=1e-5)      # ∫ ṁ dt = ρp V
    assert close(res["burn"]["Isp"], res["burn"]["total_impulse"] / (m.mass() * G0))


def test_bates_rule_gives_same_area_at_ignition_and_burnout():
    res, _ = evaluate(PRESET)                                        # L0 = (3D + d0)/2
    Ab = res["burn"]["history"]["burn_area"]
    assert close(Ab[0], Ab[-1], rel=1e-9) and max(Ab) > Ab[0]


def test_inhibited_ends_burn_progressively():
    cfg = variant(components__grain__inhibited_ends=True)
    res, issues = evaluate(cfg)
    assert res is not None, issues
    check_history(cfg, res)
    p = res["burn"]["history"]["pressure"]
    assert all(b > a for a, b in zip(p, p[1:]))
    assert close(res["grain"]["web"], (0.3 - 0.1) / 2)


def test_short_segments_burn_out_along_the_length():
    cfg = variant(components__grain__segment_length=0.15)
    res, issues = evaluate(cfg)
    assert res is not None, issues
    check_history(cfg, res)
    assert close(res["grain"]["web"], 0.15 / 2)


def test_zero_exponent_gives_constant_burn_rate():
    cfg = variant(propellantProperties__burn_rate_exponent=0.0, propellantProperties__burn_rate_coefficient=6.0)
    res, issues = evaluate(cfg)
    assert res is not None, issues
    check_history(cfg, res)
    assert close(res["burn"]["burn_time"], 0.1 / 6e-3, rel=1e-9)     # web / a
    h = res["burn"]["history"]
    assert all(close(p / k, h["pressure"][0] / h["Kn"][0]) for p, k in zip(h["pressure"], h["Kn"]))   # p ∝ Kn


def test_throat_scaling_of_pressure():
    small, _ = evaluate(PRESET)
    cfg = variant(components__nozzle__throat_diameter=PRESET["components"]["nozzle"]["throat_diameter"] * math.sqrt(1.2))
    large, _ = evaluate(cfg)
    n = PRESET["propellantProperties"]["burn_rate_exponent"]
    for a, b in zip(small["burn"]["history"]["pressure"], large["burn"]["history"]["pressure"]):
        assert close(b / a, 1.2 ** (-1 / (1 - n)))                  # p ∝ Kn^(1/(1-n))


def test_more_segments_with_proportional_throat():
    cfg = variant(components__grain__segments=8,
                  components__nozzle__throat_diameter=PRESET["components"]["nozzle"]["throat_diameter"] * math.sqrt(2))
    base, _ = evaluate(PRESET)
    double, _ = evaluate(cfg)
    assert close(double["burn"]["max_pressure"], base["burn"]["max_pressure"])
    assert close(double["burn"]["burn_time"], base["burn"]["burn_time"])
    assert close(double["burn"]["total_impulse"], 2 * base["burn"]["total_impulse"], rel=1e-6)


def test_stations_are_at_the_maximum_pressure():
    res, _ = evaluate(PRESET)
    chamber = next(s for s in res["stations"] if s["name"] == "Chamber")
    assert close(chamber["pressure"], res["burn"]["max_pressure"])
    assert close(res["performance"]["thrust"], res["burn"]["max_thrust"])


def test_random_motors():
    rng = random.Random(3)
    checked = 0
    for _ in range(120):
        D = rng.uniform(0.1, 1.0)
        d0 = rng.uniform(0.2, 0.6) * D
        cfg = variant(
            components__grain__segments=rng.randint(1, 6),
            components__grain__outer_diameter=D, components__grain__core_diameter=d0,
            components__grain__segment_length=rng.uniform(0.5, 4) * D,
            components__grain__inhibited_ends=rng.random() < 0.3,
            components__nozzle__throat_diameter=d0 * rng.uniform(0.3, 0.6),
            components__nozzle__area_ratio=rng.uniform(3, 30),
            propellantProperties__burn_rate_exponent=rng.uniform(0, 0.6),
            ambientProperties__pressure=rng.choice([0, 101325]),
        )
        res, issues = evaluate(cfg)
        if res is None:
            continue
        check_history(cfg, res)
        assert close(res["burn"]["burnt_mass"], Model(cfg).mass(), rel=1e-4)
        checked += 1
    assert checked > 40


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("changes, path", [
    (dict(propellantProperties__burn_rate_exponent=1.0), ["propellantProperties", "burn_rate_exponent"]),
    (dict(propellantProperties__burn_rate_coefficient=0), ["propellantProperties", "burn_rate_coefficient"]),
    (dict(propellantProperties__density=None), ["propellantProperties", "density"]),
    (dict(components__grain__core_diameter=0.3), ["components", "grain", "core_diameter"]),
    (dict(components__grain__segments=2.5), ["components", "grain", "segments"]),
    (dict(components__grain__segment_length=0), ["components", "grain", "segment_length"]),
    (dict(components__nozzle__throat_diameter=0.12), ["components", "grain", "core_diameter"]),
    (dict(components__nozzle__area_ratio=None), ["components", "nozzle", "area_ratio"]),
    (dict(components__nozzle__throat_diameter=None), ["components", "nozzle", "throat_diameter"]),
    (dict(components__grain__inhibited_ends="maybe"), ["components", "grain", "inhibited_ends"]),
    (dict(hotGasProperties__R=None), ["hotGasProperties", "R"]),
])
def test_validation_flags_wrong_inputs(changes, path):
    issues = validate_inputs(variant(**changes))
    assert any(i["level"] == "error" and i["path"] == path for i in issues), issues


@pytest.mark.parametrize("changes, path", [
    (dict(propellantProperties__burn_rate_exponent=0.8), ["propellantProperties", "burn_rate_exponent"]),
    (dict(propellantProperties__density=2500), ["propellantProperties", "density"]),
    (dict(components__nozzle__throat_diameter=0.08), ["components", "grain", "core_diameter"]),
])
def test_validation_warns_unusual_inputs(changes, path):
    issues = validate_inputs(variant(**changes))
    assert not issues.has_errors, issues
    assert any(i["level"] == "warning" and i["path"] == path for i in issues), issues


def test_unchoked_throat_is_an_error():
    res, issues = evaluate(variant(propellantProperties__burn_rate_coefficient=0.05, components__nozzle__throat_diameter=0.09))
    assert res is None
    assert any(i["level"] == "error" and "choked" in i["message"] for i in issues), issues


def test_separation_and_shock_are_warned():
    res, issues = evaluate(variant(components__nozzle__area_ratio=60))
    assert res is not None
    assert any(i["level"] == "warning" and "Summerfield" in i["message"] for i in issues), issues
    res, issues = evaluate(variant(components__nozzle__area_ratio=150))
    assert res is not None
    assert any(i["level"] == "warning" and "shock" in i["message"] for i in issues), issues


def test_very_high_pressure_is_warned():
    _, issues = evaluate(variant(components__nozzle__throat_diameter=0.035))
    assert any(i["level"] == "warning" and "MPa" in i["message"] and "throat_diameter" in i["path"] for i in issues), issues


# ---------------------------------------------------------------------------
# Exam text, CLI and API
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("changes", [{}, dict(ambientProperties__pressure=0), dict(components__grain__inhibited_ends=True)])
def test_exam_text(changes):
    cfg = variant(**changes)
    text, data = generate_exercise_text(cfg), generate_data_section(cfg)
    assert "BATES" in text and "a = 3,54" in data
    assert ("inibite" in text) == bool(cfg["components"]["grain"].get("inhibited_ends"))


def test_cli_prints_the_hand_check_values():
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        res = run_engine(copy.deepcopy(PRESET))
    out = buffer.getvalue()
    assert f"Kn = Ab/At               = {res['burn']['history']['Kn'][0]:.3f}" in out
    assert f"{res['burn']['total_impulse'] / 1000:.3f} kN s" in out


flask = pytest.importorskip("flask")


@pytest.fixture(scope="module")
def client():
    from gui.server import app
    return app.test_client()


def test_api_runs_the_preset(client):
    assert client.get("/api/presets").get_json()["solidRocket"] == PRESET
    r = client.post("/api/run", json=PRESET).get_json()
    assert r["ok"], r.get("error")
    assert [s["name"] for s in r["results"]["stations"]] == ["Chamber", "Throat", "Nozzle exit"]
    assert len(r["results"]["burn"]["history"]["time"]) > 100
    assert "BATES" in r["exam"]["text"]


def test_api_export_parse_roundtrip(client):
    text = client.post("/api/export", json=PRESET).get_json()["text"]
    back = client.post("/api/parse", json={"text": text}).get_json()
    assert back["ok"] and back["config"] == PRESET


def test_api_sweep(client):
    values = [0.04, 0.06, 0.067, 0.08, 0.2]
    r = client.post("/api/sweep", json={"config": PRESET, "path": ["components", "nozzle", "throat_diameter"],
                                        "values": values}).get_json()
    pts = r["points"]
    assert "error" in pts[-1]                                         # Ap/At < 1
    ok = [p for p in pts if "error" not in p]
    assert len(ok) >= 3
    # a larger throat lowers the pressure and lengthens the burn
    assert all(a["max_pressure"] > b["max_pressure"] and a["burn_time"] < b["burn_time"] for a, b in zip(ok, ok[1:]))
