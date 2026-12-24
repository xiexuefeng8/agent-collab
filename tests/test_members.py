"""Member imports and management use detached configuration, never real CLIs."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import ac_members
except ModuleNotFoundError:
    ac_members = None


def configuration():
    return {"members": {}, "tested": {}, "scenes": {}, "extension": {"keep": [1]}}


def registry_member(name="one", **fields):
    return dict(id=name, kind="acp", name="Assistant", short="A", find=[name], **fields)


def discovered(spec):
    return ["/local/" + spec["id"]] + spec.get("args", [])


class MemberImportsTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(ac_members, "the pure member configuration module is missing")
        self.config = configuration()

    def imported(self, **fields):
        return ac_members.merge_discovered(self.config, [registry_member(**fields)], discovered)[0]

    def test_import_copies_full_discovered_argv_and_tracks_only_member_defaults(self):
        registry = [registry_member(args=["--profile", "acp"], login=["auth", "login"])]
        config, changes = ac_members.merge_discovered(self.config, registry, discovered)
        self.assertEqual(config["members"]["one"], {
            "kind": "acp", "cmd": ["/local/one", "--profile", "acp"],
            "label": "Assistant", "short": "A", "login": ["auth", "login"],
        })
        self.assertEqual(config["member_provenance"]["one"]["defaults"], config["members"]["one"])
        self.assertEqual(changes, [{"name": "one", "action": "added", "fields": ["cmd", "kind", "label", "login", "short"]}])
        config["members"]["one"]["login"].append("mutated")
        config["extension"]["keep"].append(2)
        self.assertEqual(registry[0]["login"], ["auth", "login"])
        self.assertEqual(config["member_provenance"]["one"]["defaults"]["login"], ["auth", "login"])
        self.assertEqual(self.config, configuration())

    def test_missing_discovery_leaves_configuration_and_provenance_unchanged(self):
        self.config = self.imported()
        config, changes = ac_members.merge_discovered(self.config, [registry_member()], lambda spec: None)
        self.assertEqual(config, self.config)
        self.assertIsNot(config, self.config)
        self.assertEqual(changes, [])

    def test_legacy_member_is_preserved_even_when_it_matches_registry_values(self):
        self.config["members"]["one"] = {
            "kind": "acp", "cmd": ["/deleted/custom", "--custom"], "label": "Assistant",
            "account_label": "work", "tags": ["personal"], "model": "my-model",
            "env": {"set": {"PROFILE": "work"}}, "unknown": {"keep": [3]},
        }
        original = deepcopy(self.config)
        config, changes = ac_members.merge_discovered(self.config, [registry_member(login=["login"])], discovered)
        self.assertEqual(config, original)
        self.assertEqual(changes, [])
        self.assertEqual(self.config, original)

    def test_unchanged_defaults_refresh_and_command_change_invalidates_test(self):
        self.config = self.imported(login=["login"])
        self.config["members"]["one"].update(model="custom", account_label="work", tags=["fast"])
        self.config["tested"]["one"] = {"answers": False}
        newer = dict(registry_member(), name="New name", args=["acp"], login=["auth", "login"])
        config, changes = ac_members.merge_discovered(self.config, [newer], discovered)
        self.assertEqual(config["members"]["one"]["cmd"], ["/local/one", "acp"])
        self.assertEqual(config["members"]["one"]["label"], "New name")
        self.assertEqual(config["members"]["one"]["login"], ["auth", "login"])
        self.assertEqual(config["members"]["one"]["model"], "custom")
        self.assertEqual(config["members"]["one"]["account_label"], "work")
        self.assertEqual(config["members"]["one"]["tags"], ["fast"])
        self.assertNotIn("one", config["tested"])
        self.assertEqual(changes, [{"name": "one", "action": "updated", "fields": ["cmd", "label", "login"]}])
        self.assertEqual(self.config["members"]["one"]["cmd"], ["/local/one"])

    def test_only_label_changes_keep_test_results(self):
        self.config = self.imported()
        self.config["tested"]["one"] = {"answers": True}
        config, changes = ac_members.merge_discovered(self.config, [dict(registry_member(), name="Renamed")], discovered)
        self.assertEqual(config["tested"]["one"], {"answers": True})
        self.assertEqual(changes[0]["fields"], ["label"])

    def test_observed_custom_fields_stay_custom_even_if_later_default_matches(self):
        self.config = self.imported(login=["login"])
        self.config["members"]["one"].update(cmd=["/custom"], label="My name", login=["custom-login"])
        matching = dict(registry_member(), name="My name", login=["custom-login"])
        config, changes = ac_members.merge_discovered(self.config, [matching], lambda spec: ["/custom"])
        self.assertEqual(changes, [])
        config, changes = ac_members.merge_discovered(config, [registry_member(login=["new-login"])], discovered)
        self.assertEqual(config["members"]["one"]["cmd"], ["/custom"])
        self.assertEqual(config["members"]["one"]["label"], "My name")
        self.assertEqual(config["members"]["one"]["login"], ["custom-login"])
        self.assertEqual(changes, [])

    def test_missing_user_field_is_not_recreated_by_setup(self):
        self.config = self.imported(login=["login"])
        del self.config["members"]["one"]["login"]
        config, _ = ac_members.merge_discovered(self.config, [registry_member(login=["auth"])], discovered)
        self.assertNotIn("login", config["members"]["one"])

    def test_upstream_optional_field_removal_and_addition_refresh_defaults(self):
        self.config = self.imported(login=["login"])
        config, changes = ac_members.merge_discovered(self.config, [registry_member()], discovered)
        self.assertNotIn("login", config["members"]["one"])
        self.assertEqual(changes[0]["fields"], ["login"])
        config, changes = ac_members.merge_discovered(config, [registry_member(login=["auth"])], discovered)
        self.assertEqual(config["members"]["one"]["login"], ["auth"])
        self.assertEqual(changes[0]["fields"], ["login"])

    def test_disabled_member_stays_disabled_when_defaults_refresh(self):
        self.config = self.imported()
        self.config["members"]["one"]["enabled"] = False
        config, _ = ac_members.merge_discovered(self.config, [registry_member(args=["acp"])], discovered)
        self.assertFalse(config["members"]["one"]["enabled"])
        self.assertEqual(config["members"]["one"]["cmd"], ["/local/one", "acp"])

    def test_repeated_scan_is_idempotent_and_does_not_share_defaults(self):
        self.config = self.imported(login=["login"])
        config, changes = ac_members.merge_discovered(self.config, [registry_member(login=["login"])], discovered)
        self.assertEqual(config, self.config)
        self.assertEqual(changes, [])
        config["member_provenance"]["one"]["defaults"]["login"].append("different")
        self.assertEqual(self.config["member_provenance"]["one"]["defaults"]["login"], ["login"])

    def test_callback_receives_a_detached_registry_spec(self):
        registry = [registry_member(args=["acp"])]
        def mutating_discovery(spec):
            spec["args"].append("changed")
            spec["name"] = "changed"
            return ["/local/one", "acp"]
        config, _ = ac_members.merge_discovered(self.config, registry, mutating_discovery)
        self.assertEqual(registry[0]["args"], ["acp"])
        self.assertEqual(config["members"]["one"]["label"], "Assistant")

    def test_invalid_discovery_after_an_import_never_mutates_the_input(self):
        original = deepcopy(self.config)
        for invalid in ([], "/local/two", [""], [1]):
            with self.subTest(invalid=invalid):
                def bad_discovery(spec):
                    return discovered(spec) if spec["id"] == "one" else invalid
                with self.assertRaises(ValueError):
                    ac_members.merge_discovered(self.config, [registry_member(), registry_member("two")], bad_discovery)
                self.assertEqual(self.config, original)

    def test_unknown_provenance_and_member_extensions_are_preserved(self):
        self.config = self.imported()
        record = self.config["member_provenance"]["one"]
        record["unknown"] = {"keep": [1]}
        record["defaults"]["future_field"] = ["keep"]
        self.config["members"]["one"]["future_field"] = {"keep": [2]}
        config, _ = ac_members.merge_discovered(self.config, [registry_member(args=["acp"])], discovered)
        self.assertEqual(config["member_provenance"]["one"]["unknown"], {"keep": [1]})
        self.assertEqual(config["member_provenance"]["one"]["defaults"]["future_field"], ["keep"])
        self.assertEqual(config["members"]["one"]["future_field"], {"keep": [2]})
        self.config["member_provenance"]["one"]["source"] = "custom-importer"
        unchanged, changes = ac_members.merge_discovered(self.config, [registry_member(args=["acp"])], discovered)
        self.assertEqual(unchanged, self.config)
        self.assertEqual(changes, [])

    def test_removed_members_are_not_probed_during_discovery(self):
        self.config["removed_members"] = ["one"]
        def forbidden_discovery(spec):
            raise AssertionError("removed member was probed")
        config, changes = ac_members.merge_discovered(self.config, [registry_member()], forbidden_discovery)
        self.assertEqual(config, self.config)
        self.assertEqual(changes, [])

    def test_malformed_provenance_is_refused_without_rewriting_it(self):
        for provenance, removed in [([], []), ({}, "one"), ({"one": []}, []),
                                    ({"one": {"source": "registry", "defaults": []}}, []),
                                    ({"one": {"source": "registry", "defaults": {}, "custom_fields": "cmd"}}, [])]:
            with self.subTest(provenance=provenance, removed=removed):
                config = self.imported()
                config.update(member_provenance=provenance, removed_members=removed)
                original = deepcopy(config)
                with self.assertRaises(ValueError):
                    ac_members.merge_discovered(config, [registry_member()], discovered)
                self.assertEqual(config, original)


class MemberOrderTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(ac_members, "the pure member configuration module is missing")
        self.config = configuration()
        self.config["members"] = {name: {"kind": "acp", "cmd": [name]} for name in ("one", "two", "three")}
        self.scene = {"id": "ask", "prefer": ["two"]}

    def test_first_keeps_new_members_and_restored_members_in_default_candidates(self):
        self.config["scenes"]["ask"] = {"first": "one"}
        self.config["members"]["four"] = {"kind": "acp", "cmd": ["four"]}
        self.config["tested"]["three"] = {"answers": False}
        self.assertEqual(ac_members.member_order(self.config, self.scene), ["one", "two", "three", "four"])

    def test_order_is_an_allowlist_and_first_never_expands_it(self):
        self.config["scenes"]["ask"] = {"order": ["three", "two"], "first": "one"}
        self.assertEqual(ac_members.member_order(self.config, self.scene), ["three", "two"])
        self.config["scenes"]["ask"]["first"] = "two"
        self.assertEqual(ac_members.member_order(self.config, self.scene), ["two", "three"])

    def test_empty_order_means_no_members(self):
        self.config["scenes"]["ask"] = {"order": [], "first": "one"}
        self.assertEqual(ac_members.member_order(self.config, self.scene), [])

    def test_disabled_removed_unknown_and_duplicate_candidates_are_filtered(self):
        self.config["members"]["one"]["enabled"] = False
        self.config["removed_members"] = ["three"]
        self.config["scenes"]["ask"] = {"order": ["missing", "two", "one", "two", "three"]}
        original = deepcopy(self.config)
        self.assertEqual(ac_members.member_order(self.config, self.scene), ["two"])
        self.assertEqual(self.config, original)

    def test_prefer_keeps_declared_order_then_config_insertion_order(self):
        self.scene["prefer"] = ["missing", "three", "three", "two"]
        self.assertEqual(ac_members.member_order(self.config, self.scene), ["three", "two", "one"])


class MemberManagementTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(ac_members, "the pure member configuration module is missing")
        self.config, _ = ac_members.merge_discovered(configuration(), [registry_member(login=["login"])], discovered)

    def test_list_is_a_detached_config_snapshot_including_disabled_and_removed(self):
        self.config["members"]["one"]["enabled"] = False
        self.config["removed_members"] = ["old"]
        listed = ac_members.manage_member(self.config, "list", None)
        self.assertEqual(listed, self.config)
        listed["members"]["one"]["login"].append("x")
        self.assertEqual(self.config["members"]["one"]["login"], ["login"])

    def test_disable_then_enable_keeps_member_config_and_history(self):
        self.config["tested"]["one"] = {"answers": True}
        self.config["history"] = [{"member": "one", "session": "history-id"}]
        disabled = ac_members.manage_member(self.config, "disable", "one")
        self.assertFalse(disabled["members"]["one"]["enabled"])
        self.assertEqual(ac_members.member_order(disabled, {"id": "ask", "prefer": []}), [])
        enabled = ac_members.manage_member(disabled, "enable", "one")
        self.assertTrue(enabled["members"]["one"]["enabled"])
        self.assertEqual(enabled["tested"], self.config["tested"])
        self.assertEqual(enabled["history"], self.config["history"])
        self.assertNotIn("enabled", self.config["members"]["one"])

    def test_remove_cleans_routing_and_test_cache_preserving_history_and_extensions(self):
        self.config["members"]["two"] = {"kind": "acp", "cmd": ["two"]}
        self.config["tested"]["one"] = {"answers": True}
        self.config["history"] = [{"member": "one", "session": "keep"}]
        self.config["scenes"]["ask"] = {
            "first": "one", "order": ["one"], "fallback": ["one", "two"],
            "set": {"one": {"model": "x"}, "two": {"model": "y"}}, "unknown": {"one": "keep"},
        }
        config = ac_members.manage_member(self.config, "remove", "one")
        self.assertNotIn("one", config["members"])
        self.assertNotIn("one", config["tested"])
        self.assertNotIn("one", config["member_provenance"])
        self.assertEqual(config["removed_members"], ["one"])
        self.assertEqual(config["scenes"]["ask"], {
            "order": [], "fallback": ["two"], "set": {"two": {"model": "y"}}, "unknown": {"one": "keep"},
        })
        self.assertEqual(config["history"], self.config["history"])
        self.assertEqual(config["extension"], {"keep": [1]})
        self.assertIn("one", self.config["members"])
        rescanned, changes = ac_members.merge_discovered(config, [registry_member()], discovered)
        self.assertNotIn("one", rescanned["members"])
        self.assertEqual(changes, [])

    def test_edit_changes_only_explicit_allowed_fields_and_pins_even_equal_default(self):
        self.config["members"]["one"]["unknown"] = {"keep": [5]}
        values = {"label": "Assistant", "account_label": "work", "login": ["auth"], "tags": ["review", "fast"]}
        config = ac_members.manage_member(self.config, "edit", "one", values)
        config, _ = ac_members.merge_discovered(config, [dict(registry_member(), name="Upstream rename", login=["login"])], discovered)
        for field, value in values.items():
            self.assertEqual(config["members"]["one"][field], value)
        self.assertEqual(config["members"]["one"]["cmd"], ["/local/one"])
        self.assertEqual(config["members"]["one"]["unknown"], {"keep": [5]})
        config["members"]["one"]["tags"].append("later")
        self.assertEqual(values["tags"], ["review", "fast"])
        self.assertNotIn("account_label", self.config["members"]["one"])

    def test_edit_none_removes_field_and_prevents_setup_restoring_it(self):
        config = ac_members.manage_member(self.config, "edit", "one", {"login": None})
        config, _ = ac_members.merge_discovered(config, [registry_member(login=["auth"])], discovered)
        self.assertNotIn("login", config["members"]["one"])

    def test_management_rejects_unknown_actions_members_and_malformed_edits_atomically(self):
        original = deepcopy(self.config)
        for action, name, values in [
            ("overwrite", "one", None), ("enable", "missing", None),
            ("edit", "one", {"cmd": ["bad"]}), ("edit", "one", {}),
            ("edit", "one", {"label": ["bad"]}), ("edit", "one", {"account_label": 3}),
            ("edit", "one", {"login": "auth login"}), ("edit", "one", {"login": [""]}),
            ("edit", "one", {"tags": [3]}), ("disable", "one", {"label": "ignored"}),
            ("list", "one", None), ("remove", "missing", None),
        ]:
            with self.subTest(action=action, name=name, values=values):
                with self.assertRaises(ValueError):
                    ac_members.manage_member(self.config, action, name, values)
                self.assertEqual(self.config, original)


if __name__ == "__main__":
    unittest.main()
