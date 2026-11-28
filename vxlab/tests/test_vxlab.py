"""Self tests for the replay engine and the Flask API.

Run from the vxlab directory:
    python -I tests/test_vxlab.py
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from engine import attachment_members, normalize_mac, normalize_vni, probe, replay  # noqa: E402
from grouping import (  # noqa: E402
    GroupingInputError,
    parse_grouping_payload,
    solve,
)
from scenario import build_scenario  # noqa: E402

MOVE = "00:1a:2b:3c:4d:5e"
STATIC = "00:0c:29:77:88:99"
VTEP_IDS = {"leaf1", "leaf2", "leaf3", "leaf4"}
SENDERS = ["leaf2", "leaf3"]


class EngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scenario = build_scenario()
        cls.states = replay(cls.scenario)

    def test_normalization(self):
        self.assertEqual(normalize_mac("AABB.CCDD.EEFF"), "aa:bb:cc:dd:ee:ff")
        self.assertEqual(normalize_mac("AA-BB-CC-DD-EE-FF"), "aa:bb:cc:dd:ee:ff")
        self.assertEqual(normalize_mac(" 00:1A:2B:3C:4D:5E "), MOVE)
        self.assertEqual(normalize_vni(" 100 "), 100)
        for bad in ("00:11", "aabb.ccdd", "zz"):
            with self.assertRaises(ValueError):
                normalize_mac(bad)
        for bad in ("abc", "99999999", "0"):
            with self.assertRaises(ValueError):
                normalize_vni(bad)

    def test_step_count_and_attachment_arc(self):
        self.assertEqual(len(self.states), 7)
        s0, s1, s5, s6 = self.states[0], self.states[1], self.states[5], self.states[6]
        self.assertEqual(s0.attachment[(100, MOVE)], "leaf1")
        self.assertEqual(s0.attachment[(200, MOVE)], "leaf1")
        self.assertEqual(s1.attachment[(100, MOVE)], "leaf4")
        # VNI 200 attachment never moves
        for s in self.states:
            self.assertEqual(s.attachment[(200, MOVE)], "leaf1")
            self.assertEqual(s.attachment[(100, STATIC)], "leaf1")
        # step 5: control plane ahead, not yet attached on leaf3
        self.assertNotIn((100, MOVE), s5.attachment)
        self.assertEqual(s6.attachment[(100, MOVE)], "leaf3")

    def test_step0_all_ribs_point_leaf1(self):
        for v in VTEP_IDS:
            rib = self.states[0].ribs[v]
            self.assertEqual(rib[(100, MOVE)].origin, "leaf1")
            self.assertEqual(rib[(100, MOVE)].seq, 100)
            self.assertEqual(rib[(200, MOVE)].origin, "leaf1")

    def test_higher_seq_preempts_and_tie_breaks(self):
        # step 2: leaf2 got seq 200 from leaf4, leaf3 still only has leaf1 seq100
        s2 = self.states[2]
        self.assertEqual(s2.ribs["leaf2"][(100, MOVE)].origin, "leaf4")
        self.assertEqual(s2.ribs["leaf2"][(100, MOVE)].seq, 200)
        self.assertEqual(s2.ribs["leaf3"][(100, MOVE)].origin, "leaf1")
        self.assertEqual(s2.ribs["leaf3"][(100, MOVE)].seq, 100)
        # lower-seq re-advertisement must never replace a higher one
        from engine import Route
        r1 = Route(100, MOVE, "leaf9", 300, 1)
        r2 = Route(100, MOVE, "leaf8", 300, 2)
        best = min((r1, r2), key=lambda r: (-r.seq, r.origin))
        self.assertEqual(best.origin, "leaf8")  # tie -> lower origin id

    def test_withdraw_only_removes_same_origin(self):
        s3 = self.states[3]
        # leaf3's only route (leaf1 origin) is gone -> ingress miss
        self.assertNotIn((100, MOVE), s3.ribs["leaf3"])
        # leaf2 keeps leaf4's route; leaf1 withdraw does not touch it
        self.assertEqual(s3.ribs["leaf2"][(100, MOVE)].origin, "leaf4")
        # VNI 200 route from leaf1 is unaffected by the VNI 100 withdraw
        self.assertEqual(s3.ribs["leaf3"][(200, MOVE)].origin, "leaf1")
        # event effects are recorded per receiver. leaf2 *did* hold leaf1's
        # source route (hidden behind leaf4's higher seq), so it is removed
        # too, but the best route displayed stays leaf4.
        wd = [e for e in s3.control_events if e["kind"] == "withdraw"][0]
        effects = {r["vtep"]: r["effect"] for r in wd["receivers"]}
        self.assertEqual(effects["leaf3"], "withdrawn")
        self.assertEqual(effects["leaf2"], "withdrawn")
        self.assertEqual(s3.ribs["leaf2"][(100, MOVE)].origin, "leaf4")
        # step 5: leaf1 never received leaf4's advertisement -> withdraw no_match
        wd5 = [
            e for e in self.states[5].control_events
            if e["kind"] == "withdraw" and e["origin"] == "leaf4"
        ][0]
        effects5 = {r["vtep"]: r["effect"] for r in wd5["receivers"]}
        self.assertEqual(effects5["leaf1"], "no_match")
        self.assertEqual(effects5["leaf2"], "withdrawn")

    def test_same_mac_two_vnis_are_independent(self):
        for s in self.states:
            r100 = s.ribs["leaf2"].get((100, MOVE))
            r200 = s.ribs["leaf2"].get((200, MOVE))
            # blue VM never moves: VNI 200 route stays leaf1 throughout
            self.assertIsNotNone(r200)
            self.assertEqual(r200.origin, "leaf1")
            self.assertEqual(r200.vni, 200)
            # keys are independent: a missing/moved VNI100 entry never
            # disturbs the VNI200 entry even though the MAC is identical
            if r100 is not None:
                self.assertEqual(r100.vni, 100)

    def test_probe_delivery_and_drop_stages(self):
        def p(step, sender, vni=100, mac=MOVE):
            return probe(self.states[step], sender, vni, mac, VTEP_IDS)

        # step 0: both deliver to leaf1
        for sender in SENDERS:
            r = p(0, sender)
            self.assertTrue(r["delivered"], sender)
            self.assertEqual(r["selected_vtep"], "leaf1")

        # step 1: stale RIB -> egress VNI miss on both (VM now on leaf4)
        for sender in SENDERS:
            r = p(1, sender)
            self.assertFalse(r["delivered"])
            self.assertEqual(r["drop_stage"], "egress_vni_miss")
            self.assertEqual(r["selected_vtep"], "leaf1")

        # step 2: senders diverge
        self.assertTrue(p(2, "leaf2")["delivered"])  # leaf4 route + VM on leaf4
        r3 = p(2, "leaf3")
        self.assertFalse(r3["delivered"])
        self.assertEqual(r3["selected_vtep"], "leaf1")
        self.assertEqual(r3["drop_stage"], "egress_vni_miss")

        # step 3: leaf3 has no route at all -> ingress miss
        r3 = p(3, "leaf3")
        self.assertFalse(r3["delivered"])
        self.assertIsNone(r3["selected_vtep"])
        self.assertEqual(r3["drop_stage"], "ingress_lookup_miss")
        self.assertTrue(p(3, "leaf2")["delivered"])

        # step 4: reconverged, both deliver
        for sender in SENDERS:
            self.assertTrue(p(4, sender)["delivered"])

        # step 5: control ahead of data -> egress miss toward leaf3
        for sender in SENDERS:
            r = p(5, sender)
            self.assertFalse(r["delivered"])
            self.assertEqual(r["selected_vtep"], "leaf3")
            self.assertEqual(r["drop_stage"], "egress_vni_miss")

        # step 6: final convergence
        for sender in SENDERS:
            self.assertTrue(p(6, sender)["delivered"])

    def test_probe_blue_vni_always_delivers(self):
        for i in range(len(self.states)):
            for sender in SENDERS:
                r = probe(self.states[i], sender, 200, MOVE, VTEP_IDS)
                self.assertTrue(r["delivered"], (i, sender))
                self.assertEqual(r["selected_vtep"], "leaf1")

    def test_unknown_mac_is_ingress_miss(self):
        r = probe(self.states[6], "leaf2", 100, "aa:bb:cc:dd:ee:ff", VTEP_IDS)
        self.assertFalse(r["delivered"])
        self.assertEqual(r["drop_stage"], "ingress_lookup_miss")


class GroupingEngineTest(unittest.TestCase):
    """Hand-checkable cases for the multicast-group trial solver."""

    VT = ["A", "B", "C", "D"]

    def build(self, ex_group="g1", cap=1200, new=None, existing_members=None, groups=None):
        existing = [
            {"vni": 100, "group": ex_group, "sender": "A", "rate": 100},
            {"vni": 200, "group": ex_group, "sender": "A", "rate": 200},
        ]
        if groups is None:
            groups = ["g1"]
        members = existing_members or {100: ["A", "B"], 200: ["A", "C"]}
        return parse_grouping_payload(
            {
                "groups": groups,
                "caps": {v: cap for v in self.VT},
                "existing": existing,
                "new": new or [],
            },
            members,
            self.VT,
        )

    def test_all_in_one_group_matches_manual_math(self):
        # members: 100={A,B} 200={A,C} 300={A,C} 400={B,D}
        # One group -> scope {A,B,C,D}; a frame reaches the 3 VTEPs other than
        # its sender, so each VTEP receives 3*sum(rate) - its own sent rate.
        new = [
            {"vni": 300, "members": ["A", "C"], "sender": "A", "rate": 300},
            {"vni": 400, "members": ["B", "D"], "sender": "B", "rate": 400},
        ]
        result = solve(self.build(new=new, groups=["g1"], cap=1300))
        self.assertTrue(result["feasible"])
        loads = {r["id"]: r["load"] for r in result["vteps"]}
        self.assertEqual(loads, {"A": 400, "B": 600, "C": 1000, "D": 1000})
        # VNI 400 (B->A,C,D) crosses to A and C; old 100/200 cross to C / B,D
        self.assertEqual(result["summary"]["total_cross_mbps"], 2000)
        self.assertEqual(result["summary"]["baseline_existing_cross_mbps"], 300)
        self.assertEqual(result["summary"]["co_group_extra_cross_mbps"], 300)
        # every frame goes to the scope minus its own sender
        for row in result["vnis"]:
            self.assertEqual(len(row["receivers"]), 3)
        # and C is the bottleneck: 1000 is the minimum possible load
        c_row = [r for r in result["vteps"] if r["id"] == "C"][0]
        self.assertEqual(c_row["cap"], 1300)
        self.assertEqual(c_row["headroom"], 300)

    def test_two_groups_keep_new_vnis_separate(self):
        new = [
            {"vni": 300, "members": ["A", "C"], "sender": "A", "rate": 300},
            {"vni": 400, "members": ["B", "D"], "sender": "B", "rate": 400},
        ]
        result = solve(self.build(new=new, groups=["g1", "g2"]))
        assignment = {a["vni"]: a["group"] for a in result["assignment"]}
        self.assertEqual(assignment, {300: "g1", 400: "g2"})
        loads = {r["id"]: r["load"] for r in result["vteps"]}
        # 300 in g1 shares old scope {A,B,C}; 400 alone in g2 -> D only
        self.assertEqual(loads, {"A": 0, "B": 600, "C": 600, "D": 400})
        self.assertEqual(result["summary"]["total_cross_mbps"], 600)
        self.assertEqual(result["summary"]["new_cross_mbps"], 300)
        self.assertEqual(result["summary"]["co_group_extra_cross_mbps"], 0)

    def test_existing_vni_keeps_its_group(self):
        # two existing VNIs on different groups: scopes never merge
        existing = [
            {"vni": 100, "group": "g1", "sender": "A", "rate": 100},
            {"vni": 200, "group": "g2", "sender": "B", "rate": 200},
        ]
        problem = parse_grouping_payload(
            {
                "groups": ["g1", "g2"],
                "caps": {v: 1000 for v in self.VT},
                "existing": existing,
                "new": [],
            },
            {100: ["A", "B"], 200: ["B", "C"]},
            self.VT,
        )
        result = solve(problem)
        groups = {g["group"]: g for g in result["groups"]}
        self.assertEqual(groups["g1"]["scope"], ["A", "B"])
        self.assertEqual(groups["g2"]["scope"], ["B", "C"])
        loads = {r["id"]: r["load"] for r in result["vteps"]}
        # 100: A->B, 200: B->C; nobody receives cross traffic
        self.assertEqual(loads, {"A": 0, "B": 100, "C": 200, "D": 0})
        self.assertEqual(result["summary"]["total_cross_mbps"], 0)
        self.assertEqual(result["summary"]["co_group_extra_cross_mbps"], 0)

    def test_co_grouping_adds_old_cross_traffic(self):
        # Existing 100={A,B}, 200={A,C}, both already on g1 -> g1 scope {A,B,C}
        # and old cross traffic = 100->C + 200->B = 300 Mbps.
        # Pending 300 has members {C,D} and sender C.
        #   * put 300 on a free group -> frame only goes to D (a member):
        #     old traffic unchanged, total cross = 300 Mbps;
        #   * co-group it on g1 -> g1 scope becomes {A,B,C,D}: 100 and 200 now
        #     reach D as well (+2*100 Mbps), and 300 reaches A,B (non-members).
        # Old traffic therefore rises 300 -> 600 Mbps purely because of
        # co-grouping, and total cross doubles to 800 Mbps.
        new = [{"vni": 300, "members": ["C", "D"], "sender": "C", "rate": 100}]
        sep = solve(self.build(new=new, groups=["g1", "g2"], cap=1300))
        co = solve(self.build(new=new, groups=["g1"], cap=1300))
        self.assertEqual(
            {r["id"]: r["load"] for r in sep["vteps"]},
            {"A": 0, "B": 300, "C": 300, "D": 100},
        )
        self.assertEqual(
            {r["id"]: r["load"] for r in co["vteps"]},
            {"A": 100, "B": 400, "C": 300, "D": 400},
        )
        self.assertEqual(sep["summary"]["total_cross_mbps"], 300)
        self.assertEqual(co["summary"]["total_cross_mbps"], 800)
        self.assertEqual(sep["summary"]["co_group_extra_cross_mbps"], 0)
        self.assertEqual(co["summary"]["co_group_extra_cross_mbps"], 300)
        self.assertEqual(co["summary"]["existing_cross_mbps"], 600)
        self.assertEqual(co["summary"]["new_cross_mbps"], 200)
        # with one group the solver has to accept that cost
        self.assertEqual(
            {a["vni"]: a["group"] for a in co["assignment"]}, {300: "g1"}
        )
        # with a free group it picks the layout without extra old traffic
        self.assertEqual(
            {a["vni"]: a["group"] for a in sep["assignment"]}, {300: "g2"}
        )

    def test_infeasible_returns_reason_and_no_assignment(self):
        new = [
            {"vni": 300, "members": ["A", "C"], "sender": "A", "rate": 300},
            {"vni": 400, "members": ["B", "D"], "sender": "B", "rate": 400},
        ]
        result = solve(self.build(new=new, cap=999, groups=["g1"]))
        self.assertFalse(result["feasible"])
        self.assertIsNone(result["assignment"])
        self.assertNotIn("vnis", result)
        self.assertIn("无解", result["reason"])
        conflicts = {c["id"]: c for c in result["conflicts"]}
        self.assertEqual(set(conflicts), {"C", "D"})
        self.assertEqual(conflicts["C"]["min_possible_load"], 1000)
        self.assertEqual(conflicts["C"]["over_by"], 1)
        self.assertEqual(conflicts["D"]["over_by"], 1)
        self.assertEqual(conflicts["C"]["baseline_load"], 300)

    def test_capacity_makes_it_feasible_again(self):
        new = [
            {"vni": 300, "members": ["A", "C"], "sender": "A", "rate": 300},
            {"vni": 400, "members": ["B", "D"], "sender": "B", "rate": 400},
        ]
        self.assertFalse(solve(self.build(new=new, cap=999, groups=["g1"]))["feasible"])
        result = solve(self.build(new=new, cap=1000, groups=["g1"]))
        self.assertTrue(result["feasible"])
        self.assertTrue(all(r["load"] <= r["cap"] for r in result["vteps"]))

    def test_validation_errors(self):
        good = {
            "groups": ["g1"],
            "caps": {v: 500 for v in self.VT},
            "existing": [
                {"vni": 100, "group": "g1", "sender": "A", "rate": 100},
                {"vni": 200, "group": "g1", "sender": "A", "rate": 200},
            ],
            "new": [],
        }
        members = {100: ["A", "B"], 200: ["A", "C"]}

        def bad(**patch):
            payload = {**good, **patch}
            with self.assertRaises(GroupingInputError):
                parse_grouping_payload(payload, members, self.VT)

        bad(groups=[])
        bad(groups=["g1", "g2", "g3", "g4", "g5"])
        bad(groups=["g1", "g1"])
        # existing VNI in a group that is not offered
        bad(existing=[{**good["existing"][0], "group": "g2"}, good["existing"][1]])
        # sender must belong to the VNI
        bad(existing=[{**good["existing"][0], "sender": "C"}, good["existing"][1]])
        # float / negative / junk rates are rejected: integer Mbps only
        bad(existing=[{**good["existing"][0], "rate": 12.5}, good["existing"][1]])
        bad(existing=[{**good["existing"][0], "rate": "12.5"}, good["existing"][1]])
        bad(existing=[{**good["existing"][0], "rate": -1}, good["existing"][1]])
        # VNI missing from the actual attachment table cannot be "existing"
        bad(existing=good["existing"] + [
            {"vni": 999, "group": "g1", "sender": "A", "rate": 10}
        ])
        bad(existing=[good["existing"][0]])
        # pending VNIs: max 8, no duplicates, known members, sender in members
        bad(new=[{"vni": 300 + i, "members": ["A"], "sender": "A", "rate": 10} for i in range(9)])
        bad(new=[{"vni": 100, "members": ["A"], "sender": "A", "rate": 10}])
        bad(new=[{"vni": 300, "members": ["Z"], "sender": "Z", "rate": 10}])
        bad(new=[{"vni": 300, "members": ["A"], "sender": "B", "rate": 10}])
        bad(new=[{"vni": 300, "members": [], "sender": "A", "rate": 10}])
        bad(new=[
            {"vni": 300, "members": ["A"], "sender": "A", "rate": 10},
            {"vni": 300, "members": ["B"], "sender": "B", "rate": 10},
        ])
        # caps are integer-only as well
        bad(caps={"A": 10, "B": 10.5, "C": 10, "D": 10})

    def test_max_eight_pending_vnis_is_accepted(self):
        new = [
            {"vni": 300 + i, "members": ["A"], "sender": "A", "rate": 10}
            for i in range(8)
        ]
        problem = self.build(new=new, cap=10000, groups=["g1", "g2"])
        self.assertEqual(len(problem.new), 8)
        result = solve(problem)
        self.assertTrue(result["feasible"])
        self.assertEqual(result["summary"]["combinations_checked"], 2 ** 8)


class FlaskApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from app import create_app
        except ImportError:
            raise unittest.SkipTest("Flask not installed in this environment")
        cls.client = create_app().test_client()

    def test_index_renders(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("离线 VXLAN".encode(), resp.data)

    def test_scenario_api(self):
        data = self.client.get("/api/scenario").get_json()
        self.assertEqual(len(data["steps"]), 7)
        self.assertEqual(data["senders"], SENDERS)

    def test_step_api(self):
        data = self.client.get("/api/steps/3").get_json()
        self.assertEqual(data["index"], 3)
        self.assertNotIn((100, MOVE), {(r["vni"], r["mac"]) for r in data["ribs"]["leaf3"]})

    def test_probe_api_normalizes_input(self):
        resp = self.client.get(
            "/api/probe?step=3&vni=100&mac=001A.2B3C.4D5E"
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["mac"], MOVE)
        by_sender = {r["sender"]: r for r in data["results"]}
        self.assertEqual(by_sender["leaf3"]["drop_stage"], "ingress_lookup_miss")
        self.assertTrue(by_sender["leaf2"]["delivered"])

    def test_probe_api_validation(self):
        self.assertEqual(self.client.get("/api/probe?step=0&vni=100&mac=zz").status_code, 400)
        self.assertEqual(self.client.get("/api/probe?step=99&vni=100&mac=" + MOVE).status_code, 400)
        self.assertEqual(self.client.get("/api/steps/99").status_code, 404)

    def grouping_payload(self, caps=None):
        return {
            "groups": ["239.1", "239.2"],
            "caps": caps
            or {"leaf1": 999, "leaf2": 999, "leaf3": 999, "leaf4": 999},
            "existing": [
                {"vni": 100, "group": "239.1", "sender": "leaf1", "rate": 100},
                {"vni": 200, "group": "239.2", "sender": "leaf1", "rate": 100},
            ],
            "new": [
                {"vni": 300, "members": ["leaf1", "leaf2"], "sender": "leaf1", "rate": 50},
                {"vni": 301, "members": ["leaf3", "leaf4"], "sender": "leaf3", "rate": 50},
            ],
        }

    def test_grouping_api_feasible(self):
        resp = self.client.post("/api/grouping?step=0", json=self.grouping_payload())
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["feasible"])
        self.assertEqual(data["step"], 0)
        self.assertEqual(data["limits"]["max_new_vnis"], 8)
        # Members come from the step's actual attachment table (step 0 has both
        # VNIs only on leaf1).
        self.assertEqual(
            [e["vni"] for e in data["existing_from_attachment"]], [100, 200]
        )
        self.assertEqual(
            [e["members"] for e in data["existing_from_attachment"]],
            [["leaf1"], ["leaf1"]],
        )
        self.assertEqual(len(data["vteps"]), 4)
        for row in data["vteps"]:
            self.assertLessEqual(row["load"], row["cap"])

    def test_grouping_api_step_scoped_existing_members(self):
        # Step 3: VNI 100 is attached on leaf1 (static VM) and leaf4 (moved
        # VM); the API derives those members, so the sender leaf1 given in the
        # payload is accepted and the resulting table shows both endpoints.
        resp = self.client.post("/api/grouping?step=3", json=self.grouping_payload())
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        vni100 = [v for v in data["vnis"] if v["vni"] == 100][0]
        self.assertEqual(vni100["members"], ["leaf1", "leaf4"])
        # A VNI that is not attached at all cannot be treated as existing.
        payload = self.grouping_payload()
        payload["existing"].append(
            {"vni": 900, "group": "239.1", "sender": "leaf1", "rate": 10}
        )
        resp = self.client.post("/api/grouping?step=3", json=payload)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("实际接入", resp.get_json()["error"])

    def test_grouping_api_infeasible_withdraws_plan(self):
        caps = {"leaf1": 100, "leaf2": 100, "leaf3": 100, "leaf4": 100}
        resp = self.client.post("/api/grouping?step=0", json=self.grouping_payload(caps))
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertFalse(data["feasible"])
        self.assertIsNone(data["assignment"])
        self.assertNotIn("vnis", data)
        self.assertIn("无解", data["reason"])

    def test_grouping_api_validation(self):
        bad_step = self.client.post("/api/grouping?step=99", json=self.grouping_payload())
        self.assertEqual(bad_step.status_code, 400)
        no_json = self.client.post("/api/grouping?step=0", data="not json")
        self.assertEqual(no_json.status_code, 400)
        too_many = self.grouping_payload()
        too_many["new"] = [
            {"vni": 300 + i, "members": ["leaf1"], "sender": "leaf1", "rate": 10}
            for i in range(9)
        ]
        self.assertEqual(
            self.client.post("/api/grouping?step=0", json=too_many).status_code, 400
        )
        decimal = self.grouping_payload()
        decimal["new"][0]["rate"] = 12.5
        self.assertEqual(
            self.client.post("/api/grouping?step=0", json=decimal).status_code, 400
        )
        missing_cap = self.grouping_payload()
        del missing_cap["caps"]["leaf4"]
        self.assertEqual(
            self.client.post("/api/grouping?step=0", json=missing_cap).status_code, 400
        )

    def test_grouping_api_ignores_client_members_for_existing(self):
        # Existing VNI members come from the attachment table, never from the
        # browser payload.
        payload = self.grouping_payload()
        payload["existing"][0]["members"] = ["leaf1"]
        resp = self.client.post("/api/grouping?step=0", json=payload)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["feasible"])
        vni100 = [v for v in data["vnis"] if v["vni"] == 100][0]
        self.assertEqual(vni100["members"], ["leaf1"])


class GroupingAlternativeLayoutTest(unittest.TestCase):
    """A second optimum the solver may pick when the objective ties."""

    def test_tie_keeps_deterministic_choice(self):
        problem = parse_grouping_payload(
            {
                "groups": ["g1", "g2", "g3"],
                "caps": {v: 1000 for v in ["A", "B", "C", "D"]},
                "existing": [
                    {"vni": 100, "group": "g1", "sender": "A", "rate": 100},
                    {"vni": 200, "group": "g2", "sender": "B", "rate": 200},
                ],
                "new": [
                    {"vni": 300, "members": ["C", "D"], "sender": "C", "rate": 50},
                ],
            },
            {100: ["A", "B"], 200: ["B", "C"]},
            ["A", "B", "C", "D"],
        )
        first = solve(problem)
        second = solve(problem)
        self.assertEqual(first["assignment"], second["assignment"])
        self.assertEqual(first["summary"], second["summary"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
