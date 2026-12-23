import asyncio
import importlib.util
import json
import os
import sys
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import meraki_change_preview as change_preview
import meraki_mcp_config as config
import meraki_sdk_index as sdk_index


ROOT = Path(__file__).resolve().parents[1]


class FakeFastMCP:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs

    def tool(self, *args, **kwargs):
        def decorator(func):
            return func

        return decorator

    def resource(self, *args, **kwargs):
        def decorator(func):
            return func

        return decorator

    def streamable_http_app(self):
        return object()

    def run(self, *args, **kwargs):
        return None


class FakeSection:
    def __init__(self, section_name, calls):
        self.section_name = section_name
        self.calls = calls

    def __dir__(self):
        return [
            "deleteNetwork",
            "getNetwork",
            "removeNetworkDevices",
            "updateDeviceSwitchPort",
        ]

    def __getattr__(self, method_name):
        def method(*args, **kwargs):
            self.calls.append(
                {
                    "section": self.section_name,
                    "method": method_name,
                    "args": args,
                    "kwargs": kwargs,
                }
            )
            return {"section": self.section_name, "method": method_name, "kwargs": kwargs}

        setattr(self, method_name, method)
        return method


class FakeDashboardAPI:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.calls = []
        for section in [
            "organizations",
            "networks",
            "devices",
            "wireless",
            "switch",
            "appliance",
            "camera",
            "cellularGateway",
            "sensor",
            "sm",
            "insight",
            "licensing",
            "administered",
        ]:
            setattr(self, section, FakeSection(section, self.calls))
        FakeDashboardAPI.instances.append(self)


class FakeBaseModel:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)

    def model_dump(self, exclude_none=False):
        if exclude_none:
            return {key: value for key, value in self.__dict__.items() if value is not None}
        return dict(self.__dict__)


def fake_field(default=None, default_factory=None, **kwargs):
    if default_factory is not None:
        return default_factory()
    return default


@contextmanager
def fake_runtime_modules():
    fake_meraki = types.ModuleType("meraki")
    fake_meraki.DashboardAPI = FakeDashboardAPI
    fake_meraki.exceptions = types.SimpleNamespace(APIError=type("APIError", (Exception,), {}))

    fake_mcp = types.ModuleType("mcp")
    fake_mcp_server = types.ModuleType("mcp.server")
    fake_fastmcp = types.ModuleType("mcp.server.fastmcp")
    fake_server = types.ModuleType("meraki_mcp_server")
    fake_server.MerakiMCP = FakeFastMCP
    fake_fastmcp.FastMCP = FakeFastMCP

    fake_pydantic = types.ModuleType("pydantic")
    fake_pydantic.BaseModel = FakeBaseModel
    fake_pydantic.Field = fake_field

    module_overrides = {
        "meraki": fake_meraki,
        "meraki_mcp_server": fake_server,
        "mcp": fake_mcp,
        "mcp.server": fake_mcp_server,
        "mcp.server.fastmcp": fake_fastmcp,
        "pydantic": fake_pydantic,
    }
    sentinel = object()
    originals = {name: sys.modules.get(name, sentinel) for name in module_overrides}
    FakeDashboardAPI.instances = []
    sys.modules.update(module_overrides)
    try:
        yield FakeDashboardAPI
    finally:
        for name, original in originals.items():
            if original is sentinel:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


def load_script_module(filename, module_name):
    path = ROOT / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class ConfigTests(unittest.TestCase):
    def test_caller_default_and_override(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(config.DEFAULT_MERAKI_CALLER, config.get_meraki_caller())

        with patch.dict(os.environ, {"MERAKI_PYTHON_SDK_CALLER": "InventoryTool ExampleOrg"}, clear=True):
            self.assertEqual("InventoryTool ExampleOrg", config.get_meraki_caller())

    def test_read_only_defaults_to_true_and_supports_alias(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(config.get_read_only_mode())

        with patch.dict(os.environ, {"READ_ONLY": "false"}, clear=True):
            self.assertFalse(config.get_read_only_mode())

        with patch.dict(
            os.environ,
            {"READ_ONLY": "true", "READ_ONLY_MODE": "false"},
            clear=True,
        ):
            self.assertFalse(config.get_read_only_mode())

    def test_base_url_default_and_override(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(config.DEFAULT_MERAKI_BASE_URL, config.get_meraki_base_url())

        with patch.dict(os.environ, {"MERAKI_BASE_URL": "https://api.meraki.cn/api/v1"}, clear=True):
            self.assertEqual("https://api.meraki.cn/api/v1", config.get_meraki_base_url())

        with patch.dict(os.environ, {"MERAKI_BASE_URL": "  "}, clear=True):
            self.assertEqual(config.DEFAULT_MERAKI_BASE_URL, config.get_meraki_base_url())

    def test_operation_classification(self):
        self.assertTrue(config.is_write_operation("createOrganizationNetwork"))
        self.assertTrue(config.is_write_operation("cycleDeviceSwitchPorts"))
        self.assertTrue(config.is_write_operation("generateDeviceCameraSnapshot"))
        self.assertTrue(config.is_write_operation("blinkDeviceLeds"))
        self.assertTrue(config.is_destructive_operation("deleteNetwork"))
        self.assertTrue(config.is_destructive_operation("removeNetworkDevices"))
        self.assertTrue(config.is_write_operation("releaseFromOrganizationInventory"))
        self.assertTrue(config.is_destructive_operation("releaseFromOrganizationInventory"))
        self.assertFalse(config.is_destructive_operation("updateNetwork"))

    def test_unknown_verbs_are_treated_as_writes(self):
        for method in [
            "wipeNetworkSmDevices",
            "lockNetworkSmDevices",
            "shutdownNetworkSmDevices",
            "swapNetworkApplianceWarmSpare",
            "bulkUpdateOrganizationDevicesDetails",
            "revokeAdministeredIdentitiesMeApiKeys",
            "someFutureVerbOrganizationThing",
            "post",
            "put",
            "",
        ]:
            with self.subTest(method=method):
                self.assertTrue(config.is_write_operation(method))
                self.assertFalse(config.is_read_only_operation(method))
                self.assertIsNotNone(config.guard_write_operation(method, read_only_mode=True))

        for method in ["getNetwork", "getOrganizationDevices"]:
            with self.subTest(method=method):
                self.assertFalse(config.is_write_operation(method))
                self.assertIsNone(config.guard_write_operation(method, read_only_mode=True))

    def test_destructive_classification_covers_wipe_revoke_and_bulk_delete(self):
        for method in [
            "wipeNetworkSmDevices",
            "unenrollNetworkSmDevice",
            "uninstallNetworkSmDeviceApps",
            "revokeAdministeredIdentitiesMeApiKeys",
            "detachOrganizationSaseSites",
            "batchOrganizationSaseConnectorsDelete",
            "bulkOrganizationDevicesPacketCaptureCapturesDelete",
            "createOrganizationApplianceDnsLocalProfilesAssignmentsBulkDelete",
        ]:
            with self.subTest(method=method):
                self.assertTrue(config.is_destructive_operation(method))
                blocked = json.loads(config.guard_write_operation(method, read_only_mode=False))
                self.assertTrue(blocked["confirmation_required"])
                self.assertIsNone(config.guard_write_operation(method, False, True))

        for method in ["getNetworkSmDevices", "getOrganizationConfigTemplatesDelete", "lockNetworkSmDevices"]:
            with self.subTest(method=method):
                self.assertFalse(config.is_destructive_operation(method))


    def test_disruptive_operations_require_confirmation(self):
        for method in [
            "rebootDevice",
            "shutdownNetworkSmDevices",
            "splitNetwork",
            "unbindNetwork",
            "cycleDeviceSwitchPorts",
            "moveOrganizationLicenses",
            "createNetworkApplianceDevicesRedundancySwap",
            "generateAdministeredIdentitiesMeApiKeys",
        ]:
            with self.subTest(method=method):
                self.assertTrue(config.is_destructive_operation(method))
        self.assertFalse(config.is_destructive_operation("generateDeviceCameraSnapshot"))

    def test_action_batches_with_destructive_operations_require_confirmation(self):
        def guard(actions, confirm=False, read_only=False):
            return config.guard_write_operation(
                "createOrganizationActionBatch", read_only, confirm, {"actions": actions}
            )

        update = {"resource": "/networks/N_1", "operation": "update", "body": {}}
        self.assertIsNone(guard([update]))
        for operation in ["destroy", "remove", "unbind", "Destroy", "someFutureOperation", None]:
            with self.subTest(operation=operation):
                actions = [update, {"resource": "/networks/N_2", "operation": operation, "body": {}}]
                blocked = json.loads(guard(actions))
                self.assertEqual([f"{operation} /networks/N_2"], blocked["actions_requiring_confirmation"])
                self.assertIsNone(guard(actions, confirm=True))
                self.assertIn("READ_ONLY_MODE", guard(actions, confirm=True, read_only=True))
        for malformed in [None, "destroy", ["destroy"], [{}]]:
            with self.subTest(malformed=malformed):
                self.assertIsNotNone(guard(malformed))


class SdkClassificationDriftTests(unittest.TestCase):
    """Run against the installed Meraki SDK so upgrades cannot silently add unreviewed verbs."""

    @staticmethod
    def _sdk_methods():
        import meraki

        dashboard = meraki.DashboardAPI(api_key="dummy", suppress_logging=True)
        for section_name in dir(dashboard):
            section = getattr(dashboard, section_name)
            if section_name.startswith("_") or not hasattr(section, "_session"):
                continue
            for method_name in dir(section):
                if not method_name.startswith("_") and callable(getattr(section, method_name)):
                    yield section_name, method_name

    def setUp(self):
        try:
            import meraki  # noqa: F401
        except ImportError:
            self.skipTest("Meraki SDK is not installed")

    def test_every_sdk_method_starts_with_a_reviewed_verb(self):
        known = config.READ_ONLY_PREFIXES + config.WRITE_PREFIXES
        unreviewed = sorted(
            f"{section}.{method}"
            for section, method in self._sdk_methods()
            if not any(
                method.startswith(prefix) and not method[len(prefix):len(prefix) + 1].islower()
                for prefix in known
            )
        )
        self.assertEqual(
            [],
            unreviewed,
            "New SDK verbs found. Add them to WRITE_PREFIXES in meraki_mcp_config.py "
            "(and DESTRUCTIVE_PREFIXES if they delete or wipe data).",
        )

    def test_sdk_delete_like_methods_require_confirmation(self):
        import re

        pattern = re.compile(r"Delete|Remove|Release|Wipe|Revoke|Unenroll|Uninstall")
        missed = sorted(
            f"{section}.{method}"
            for section, method in self._sdk_methods()
            if not config.is_read_only_operation(method)
            and pattern.search(method[0].upper() + method[1:])
            and not config.is_destructive_operation(method)
        )
        self.assertEqual([], missed)


    def test_destructive_sdk_methods_do_not_use_a_safe_batch_operation(self):
        import inspect
        import re

        import meraki

        batch = meraki.DashboardAPI(api_key="dummy", suppress_logging=True).batch
        checked, missed = 0, []
        for section in vars(batch).values():
            for name in dir(section):
                if name.startswith("_") or not config.is_destructive_operation(name):
                    continue
                match = re.search(r'"operation": "([^"]+)"', inspect.getsource(getattr(section, name)))
                if match:
                    checked += 1
                    if match[1] in config.SAFE_BATCH_OPERATIONS:
                        missed.append(f"{name}: {match[1]}")
        self.assertGreater(checked, 50)
        self.assertEqual([], missed)


class DynamicServerSafetyTests(unittest.TestCase):
    def test_destructive_action_batch_requires_and_strips_confirmation(self):
        with patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "READ_ONLY_MODE": "false", "ENABLE_FILE_CACHING": "false"},
            clear=True,
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_batch")
            params = {"organizationId": "1", "confirmed": True,
                      "actions": [{"resource": "/networks/N_1", "operation": "destroy", "body": {}}]}
            args = ("organizations", "createOrganizationActionBatch")
            self.assertTrue(json.loads(module._call_meraki_method_internal(*args, params))["confirmation_required"])
            self.assertEqual([], module.dashboard.calls)
            module._call_meraki_method_internal(*args, {**params, config.CONFIRM_DESTRUCTIVE_ACTION_PARAM: True})
            self.assertEqual(params, module.dashboard.calls[0]["kwargs"])

    def test_read_caller_never_runs_a_write(self):
        with patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "READ_ONLY_MODE": "false", "ENABLE_FILE_CACHING": "false"},
            clear=True,
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_read_caller")

            def call(method):
                return json.loads(asyncio.run(module.call_meraki_api_read(
                    "networks", method, {"networkId": "N_1", config.CONFIRM_DESTRUCTIVE_ACTION_PARAM: True})))

            for method in ["deleteNetwork", "updateNetwork", "createNetworkGroupPolicy"]:
                self.assertIn("only runs get*/list*", call(method)["error"])
            self.assertEqual([], module.dashboard.calls)
            self.assertEqual("getNetwork", call("getNetwork")["method"])

    def test_inventory_release_requires_write_mode_and_confirmation(self):
        for read_only, confirmed, expected_error in [
            ("true", False, "Write operation blocked - READ_ONLY_MODE is enabled"),
            ("true", True, "Write operation blocked - READ_ONLY_MODE is enabled"),
            ("false", False, "Destructive operation requires explicit confirmation"),
            ("false", True, None),
        ]:
            with self.subTest(read_only=read_only, confirmed=confirmed), patch.dict(
                os.environ,
                {"MERAKI_API_KEY": "dummy", "READ_ONLY_MODE": read_only,
                 "ENABLE_FILE_CACHING": "false"},
                clear=True,
            ), fake_runtime_modules():
                module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_release")
                params = {"organizationId": "123", "serials": ["Q234-ABCD-5678"],
                          config.CONFIRM_DESTRUCTIVE_ACTION_PARAM: confirmed}
                response = json.loads(module._call_meraki_method_internal(
                    "organizations", "releaseFromOrganizationInventory", params))
                if expected_error:
                    self.assertEqual(expected_error, response["error"])
                    self.assertEqual([], module.dashboard.calls)
                else:
                    self.assertEqual("releaseFromOrganizationInventory", response["method"])
                    self.assertEqual(1, len(module.dashboard.calls))
                    self.assertEqual(
                        {"organizationId": "123", "serials": ["Q234-ABCD-5678"]},
                        module.dashboard.calls[0]["kwargs"],
                    )
                self.assertEqual(confirmed, params[config.CONFIRM_DESTRUCTIVE_ACTION_PARAM])

    def test_dynamic_dashboard_receives_configured_base_url(self):
        with patch.dict(
            os.environ,
            {
                "MERAKI_API_KEY": "dummy",
                "MERAKI_BASE_URL": "https://api.meraki.cn/api/v1",
            },
            clear=True,
        ), fake_runtime_modules() as dashboard_cls:
            load_script_module("meraki-mcp-dynamic.py", "test_dynamic_base_url")

        self.assertEqual("https://api.meraki.cn/api/v1", dashboard_cls.instances[0].kwargs["base_url"])
        self.assertEqual(config.DEFAULT_MERAKI_CALLER, dashboard_cls.instances[0].kwargs["caller"])

    def test_dynamic_dashboard_receives_caller_override(self):
        with patch.dict(
            os.environ,
            {"MERAKI_API_KEY": "dummy", "MERAKI_PYTHON_SDK_CALLER": "InventoryTool ExampleOrg"},
            clear=True,
        ), fake_runtime_modules() as dashboard_cls:
            load_script_module("meraki-mcp-dynamic.py", "test_dynamic_caller")
            self.assertEqual("InventoryTool ExampleOrg", dashboard_cls.instances[0].kwargs["caller"])

    def test_dynamic_blocks_writes_by_default(self):
        with patch.dict(os.environ, {"MERAKI_API_KEY": "dummy"}, clear=True), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_read_only")
            response = json.loads(
                module._call_meraki_method_internal(
                    "networks",
                    "deleteNetwork",
                    {"networkId": "N_123"},
                )
            )

            self.assertEqual("Write operation blocked - READ_ONLY_MODE is enabled", response["error"])
            self.assertEqual([], module.dashboard.calls)

    def test_dynamic_requires_and_strips_destructive_confirmation(self):
        with patch.dict(
            os.environ,
            {"MERAKI_API_KEY": "dummy", "READ_ONLY_MODE": "false"},
            clear=True,
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_confirm")
            missing_confirmation = json.loads(
                module._call_meraki_method_internal(
                    "networks",
                    "deleteNetwork",
                    {"networkId": "N_123"},
                )
            )
            confirmed = json.loads(
                module._call_meraki_method_internal(
                    "networks",
                    "deleteNetwork",
                    {
                        "networkId": "N_123",
                        config.CONFIRM_DESTRUCTIVE_ACTION_PARAM: True,
                    },
                )
            )

            self.assertEqual(
                "Destructive operation requires explicit confirmation",
                missing_confirmation["error"],
            )
            self.assertEqual("deleteNetwork", confirmed["method"])
            self.assertNotIn(
                config.CONFIRM_DESTRUCTIVE_ACTION_PARAM,
                module.dashboard.calls[-1]["kwargs"],
            )


    def test_dynamic_blocks_unlisted_write_verbs_in_read_only_mode(self):
        with patch.dict(os.environ, {"MERAKI_API_KEY": "dummy"}, clear=True), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_read_only_verbs")
            for method in ["wipeNetworkSmDevices", "lockNetworkSmDevices", "bulkUpdateOrganizationDevicesDetails"]:
                with self.subTest(method=method):
                    response = json.loads(
                        module._call_meraki_method_internal("sm", method, {"networkId": "N_123"})
                    )
                    self.assertEqual(
                        "Write operation blocked - READ_ONLY_MODE is enabled", response["error"]
                    )
            self.assertEqual([], module.dashboard.calls)

    def test_dynamic_rejects_internal_sections_and_private_methods(self):
        with patch.dict(
            os.environ,
            {"MERAKI_API_KEY": "dummy", "READ_ONLY_MODE": "false"},
            clear=True,
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_allowlist")
            session_calls = []

            def record(*args, **kwargs):
                session_calls.append((args, kwargs))
                return {"ok": True}

            module.dashboard._session = types.SimpleNamespace(post=record, put=record, get=record)
            module.dashboard.batch = types.SimpleNamespace(getSomething=record)
            module.dashboard.networks._private = record

            for section, method in [
                ("_session", "post"),
                ("_session", "put"),
                ("_session", "get"),
                ("batch", "getSomething"),
                ("__class__", "mro"),
                ("networks", "_private"),
                ("networks", "__init__"),
            ]:
                with self.subTest(section=section, method=method):
                    response = json.loads(
                        module._call_meraki_method_internal(section, method, {"url": "/organizations"})
                    )
                    self.assertIn("error", response)
                    info = json.loads(asyncio.run(module.get_method_info(section, method)))
                    self.assertIn("error", info)

            self.assertEqual([], session_calls)
            self.assertEqual([], module.dashboard.calls)

            allowed = json.loads(
                module._call_meraki_method_internal("networks", "getNetwork", {"networkId": "N_1"})
            )
            self.assertEqual("getNetwork", allowed["method"])


class DynamicServerTruncationTests(unittest.TestCase):
    def _load(self, name, cache_dir):
        return patch.dict(
            os.environ,
            {
                "MERAKI_API_KEY": "dummy",
                "MAX_RESPONSE_TOKENS": "500",
                "RESPONSE_CACHE_DIR": cache_dir,
            },
            clear=True,
        )

    def _call_with_result(self, result):
        import tempfile

        with tempfile.TemporaryDirectory() as cache_dir, self._load("x", cache_dir), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_truncation")
            module.dashboard.networks = types.SimpleNamespace(getNetwork=lambda networkId: result)
            raw = module._call_meraki_method_internal("networks", "getNetwork", {"networkId": "N_1"})
            response = json.loads(raw)
            cached = None
            if response.get("_response_truncated"):
                cached = module.load_response_from_file(response["_full_response_cached"])
            return module, raw, response, cached

    def assert_bounded(self, module, raw, response, cached, result):
        self.assertTrue(response["_response_truncated"])
        self.assertEqual(result, cached)
        preview_chars = len(json.dumps(response["_preview"]))
        self.assertLessEqual(preview_chars, module.PREVIEW_BUDGET_CHARS)
        self.assertLess(len(raw), len(json.dumps(result)))

    def test_large_dict_response_is_actually_truncated(self):
        result = {f"key{i}": "v" * 100 for i in range(400)}
        module, raw, response, cached = self._call_with_result(result)
        self.assert_bounded(module, raw, response, cached, result)
        self.assertEqual("v" * 100, response["_preview"]["key0"])
        self.assertGreater(response["_preview"]["_omitted_keys"], 0)

    def test_dict_with_one_huge_value_is_truncated(self):
        result = {"name": "net", "items": [{"id": i, "pad": "x" * 50} for i in range(500)]}
        module, raw, response, cached = self._call_with_result(result)
        self.assert_bounded(module, raw, response, cached, result)
        self.assertEqual("net", response["_preview"]["name"])
        self.assertEqual("<list of 500 items - see cached file>", response["_preview"]["items"])
        self.assertEqual(["name", "items"], response["_keys"])

    def test_short_list_of_huge_items_is_truncated(self):
        result = [{"id": i, "blob": "x" * 5000} for i in range(2)]
        module, raw, response, cached = self._call_with_result(result)
        self.assert_bounded(module, raw, response, cached, result)
        self.assertEqual(2, response["_total_items"])
        self.assertEqual(0, response["_preview"][0]["id"])

    def test_long_list_keeps_first_items_intact(self):
        result = [{"serial": f"Q2XX-{i:04d}", "name": f"ap{i}"} for i in range(300)]
        module, raw, response, cached = self._call_with_result(result)
        self.assert_bounded(module, raw, response, cached, result)
        self.assertEqual(result[:3], response["_preview"])
        self.assertEqual(300, response["_total_items"])

    def test_serialized_budget_includes_escape_sequences_parameters_and_cache_metadata(self):
        rows = ['🟢\n"\\' * 3000]
        for budget in (7, 50, 500, 5000):
            with self.subTest(budget=budget), dynamic_module(
                "test_serialized_budget", MAX_RESPONSE_TOKENS=str(budget)
            ) as (module, directory):
                module.dashboard.networks.getNetwork = lambda networkId, perPage: rows
                params = {"networkId": "a" * 30000, "perPage": 5000}
                for _ in range(2):
                    text = module._call_meraki_method_internal("networks", "getNetwork", params)
                    self.assertLessEqual(len(text), 4 * budget)
                    summary = json.loads(text)
                    self.assertTrue(summary["_response_truncated"])
                    if budget >= 50:
                        self.assertEqual(rows, module.load_response_from_file(summary["_full_response_cached"]))
                    if budget >= 500:
                        self.assertIn("_preview", summary)
                files = json.loads(asyncio.run(module.list_cached_responses()))["files"]
                self.assertEqual(1, len(files))
                self.assertEqual(rows, module.load_response_from_file(files[0]["filepath"]))

    def test_small_response_is_returned_unchanged(self):
        result = {"id": "N_1", "name": "small"}
        _, _, response, _ = self._call_with_result(result)
        self.assertEqual(result, response)


class DynamicServerParameterTests(unittest.TestCase):
    def test_missing_required_parameter_explains_parameters_object(self):
        with patch.dict(os.environ, {"MERAKI_API_KEY": "dummy", "ENABLE_FILE_CACHING": "false"},
                        clear=True), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_missing_param")
            module.dashboard.devices = types.SimpleNamespace(
                getDeviceLldpCdp=lambda serial: {"serial": serial}
            )

            missing = json.loads(module._call_meraki_method_internal(
                "devices", "getDeviceLldpCdp", {}))
            ok = json.loads(module._call_meraki_method_internal(
                "devices", "getDeviceLldpCdp", {"serial": "Q2XX-AAAA-BBBB"}))

        self.assertEqual("Invalid parameters", missing["error"])
        self.assertEqual(["serial"], missing["missing_required_parameters"])
        self.assertEqual([], missing["received_parameters"])
        self.assertIn('parameters={"serial": "..."}', missing["hint"])
        self.assertEqual({"serial": "Q2XX-AAAA-BBBB"}, ok)


@contextmanager
def fake_meraki_module():
    fake_meraki = types.ModuleType("meraki")
    fake_meraki.DashboardAPI = FakeDashboardAPI
    fake_meraki.exceptions = types.SimpleNamespace(APIError=type("APIError", (Exception,), {}))
    sentinel = object()
    original = sys.modules.get("meraki", sentinel)
    sys.modules["meraki"] = fake_meraki
    try:
        yield
    finally:
        if original is sentinel:
            sys.modules.pop("meraki", None)
        else:
            sys.modules["meraki"] = original


def fastmcp_available():
    try:
        import mcp.server.fastmcp  # noqa: F401
    except ImportError:
        return False
    return True


@unittest.skipUnless(fastmcp_available(), "mcp.server.fastmcp is not installed")
class ToolSchemaTests(unittest.TestCase):
    def test_null_default_arguments_accept_null(self):
        for filename in ["meraki-mcp.py", "meraki-mcp-dynamic.py"]:
            with self.subTest(filename=filename), patch.dict(
                os.environ, {"MERAKI_API_KEY": "dummy", "ENABLE_FILE_CACHING": "false"}, clear=True
            ), fake_meraki_module():
                module = load_script_module(filename, f"test_schema_{filename.replace('-', '_')}")
                for tool in module.mcp._tool_manager.list_tools():
                    for name, prop in tool.parameters.get("properties", {}).items():
                        if "default" in prop and prop["default"] is None:
                            types_allowed = [prop.get("type")] + [
                                option.get("type") for option in prop.get("anyOf", [])
                            ]
                            self.assertIn("null", types_allowed, f"{tool.name}.{name}")

    def test_tools_are_annotated_as_read_only_or_destructive(self):
        import inspect

        writes = {
            "meraki-mcp.py": {"delete_network", "reboot_device", "ping_device", "create_action_batch"},
            "meraki-mcp-dynamic.py": {"call_meraki_api", "updateDeviceSwitchPort", "cache_clear", "clear_cached_files"},
        }
        for filename, expected_writes in writes.items():
            with self.subTest(filename=filename), patch.dict(
                os.environ, {"MERAKI_API_KEY": "dummy", "ENABLE_FILE_CACHING": "false"}, clear=True
            ), fake_meraki_module():
                module = load_script_module(filename, "test_annotations")
                tools = {tool.name: tool for tool in module.mcp._tool_manager.list_tools()}
                actual = {name for name, tool in tools.items() if not tool.annotations.readOnlyHint}
                self.assertLessEqual(expected_writes, actual)
                for name, tool in tools.items():
                    self.assertEqual(name in actual, tool.annotations.destructiveHint, name)
                    if filename == "meraki-mcp.py":
                        guarded = "_guard_write(" in inspect.getsource(getattr(module, name))
                        self.assertEqual(name in actual, guarded, name)
                if filename == "meraki-mcp-dynamic.py":
                    self.assertEqual(expected_writes, actual)

    def test_rf_profile_needs_only_its_documented_arguments(self):
        with patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "READ_ONLY_MODE": "false"}, clear=True
        ), fake_meraki_module():
            module = load_script_module("meraki-mcp.py", "test_rf_profile")
            asyncio.run(module.mcp.call_tool("create_wireless_rf_profile", {
                "network_id": "N_1", "name": "p", "band_selection_type": "ap", "min_bitrate_type": "band"}))
            self.assertEqual({"bandSelectionType": "ap", "minBitrateType": "band"},
                             module.dashboard.calls[0]["kwargs"])

    def test_explicit_null_reaches_tool(self):
        with patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "ENABLE_FILE_CACHING": "false"}, clear=True
        ), fake_meraki_module():
            module = load_script_module("meraki-mcp-dynamic.py", "test_schema_null_call")
            asyncio.run(module.mcp.call_tool("getOrganizationNetworks", {"organizationId": None}))

        self.assertEqual("getOrganizationNetworks", module.dashboard.calls[-1]["method"])


class DocumentationTests(unittest.TestCase):
    """Catch the doc drift that has happened before: renamed tools and stale counts."""

    STALE = [
        "list_available_tools",
        "search_tools",
        "get_tool_info",
        "organizations_getOrganization",
        "networks_getNetwork",
        "update_meraki.py",
        "804",
        "40 curated",
        "40 hand-coded",
    ]

    def test_docs_do_not_mention_removed_tools_or_old_counts(self):
        found = []
        for path in sorted(ROOT.glob("*.md")) + [ROOT / "entrypoint.sh", ROOT / "inspect_tools.py"]:
            text = path.read_text()
            found += [f"{path.name}: {term}" for term in self.STALE if term in text]
        self.assertEqual([], found)

    def test_documented_tool_counts_match_the_servers(self):
        import re

        manual = (ROOT / "meraki-mcp.py").read_text()
        manual_tools = len(re.findall(r"^@(?:mcp\.tool\(\)|threaded_tool)$", manual, flags=re.M))
        dynamic = (ROOT / "meraki-mcp-dynamic.py").read_text()
        dynamic_tools = len(re.findall(r"^@mcp\.tool\(\)$", dynamic, flags=re.M))

        self.assertIn(f"**{manual_tools} curated tools**", (ROOT / "README.md").read_text())
        comparison = (ROOT / "COMPARISON.md").read_text()
        self.assertIn(f"{manual_tools} hand-written tools", comparison)
        self.assertIn(f"{dynamic_tools} tools:", comparison)

    def test_sdk_sections_cover_every_section_of_the_installed_sdk(self):
        try:
            import meraki
        except ImportError:
            self.skipTest("Meraki SDK is not installed")

        dashboard = meraki.DashboardAPI(api_key="dummy", suppress_logging=True)
        sdk_sections = {
            name for name in dir(dashboard)
            if not name.startswith("_") and hasattr(getattr(dashboard, name), "_session")
        }
        self.assertEqual([], sorted(sdk_sections - set(config.SDK_SECTIONS)))
        self.assertEqual([], sorted(set(config.SDK_SECTIONS) - sdk_sections))


class DependencyLockTests(unittest.TestCase):
    """requirements.txt is the lockfile generated from pyproject.toml; keep them in step."""

    @classmethod
    def setUpClass(cls):
        import tomllib

        try:
            from packaging.requirements import Requirement
            from packaging.utils import canonicalize_name
        except ImportError:
            raise unittest.SkipTest("packaging is not installed")

        cls.canonicalize_name = staticmethod(canonicalize_name)
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        cls.project = project
        cls.direct = [Requirement(spec) for spec in project["dependencies"]]
        cls.lock_text = (ROOT / "requirements.txt").read_text()
        cls.locked = {}
        for line in cls.lock_text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                requirement = Requirement(line)
                cls.locked[canonicalize_name(requirement.name)] = requirement

    def test_lockfile_is_generated_from_pyproject(self):
        self.assertIn("uv pip compile pyproject.toml", self.lock_text.splitlines()[1])

    def test_every_locked_package_is_pinned_to_one_version(self):
        unpinned = sorted(
            name for name, requirement in self.locked.items()
            if [spec.operator for spec in requirement.specifier] != ["=="]
        )
        self.assertEqual([], unpinned)

    def test_direct_dependencies_are_locked_within_their_allowed_range(self):
        for requirement in self.direct:
            name = self.canonicalize_name(requirement.name)
            with self.subTest(dependency=name):
                self.assertIn(name, self.locked)
                pinned = next(iter(self.locked[name].specifier)).version
                self.assertTrue(
                    requirement.specifier.contains(pinned, prereleases=True),
                    f"requirements.txt pins {name}=={pinned}, outside '{requirement.specifier}' "
                    "from pyproject.toml; regenerate the lockfile",
                )

    def test_project_metadata_is_filled_in(self):
        self.assertNotIn("Add your description", self.project["description"])
        self.assertEqual((ROOT / ".python-version").read_text().strip(),
                         self.project["requires-python"].lstrip(">="))


@contextmanager
def dynamic_module(name, **env):
    """Load the dynamic server with fake SDK modules and a temporary cache directory."""
    import tempfile

    with tempfile.TemporaryDirectory() as cache_dir:
        environ = {"MERAKI_API_KEY": "dummy", "RESPONSE_CACHE_DIR": cache_dir}
        environ.update(env)
        with patch.dict(os.environ, environ, clear=True), fake_runtime_modules():
            yield load_script_module("meraki-mcp-dynamic.py", name), Path(cache_dir)


class MemoryCacheBoundTests(unittest.TestCase):
    def test_cache_evicts_oldest_entries_beyond_the_cap(self):
        with dynamic_module("test_cache_cap", CACHE_MAX_ITEMS="3") as (module, _):
            cache = module.SimpleCache()
            for i in range(5):
                cache.set(f"k{i}", i)
            self.assertEqual(["k2", "k3", "k4"], list(cache.cache))
            self.assertEqual(list(cache.cache), list(cache.timestamps))
            self.assertIsNone(cache.get("k0"))
            self.assertEqual(4, cache.get("k4"))

            cache.set("k2", "refreshed")
            cache.set("k5", 5)
            self.assertEqual(["k4", "k2", "k5"], list(cache.cache))
            self.assertEqual(3, cache.stats()["total_items"])
            self.assertEqual(3, cache.stats()["max_items"])

    def test_expired_entries_are_purged_when_storing(self):
        with dynamic_module("test_cache_expiry", CACHE_TTL_SECONDS="100") as (module, _):
            cache = module.SimpleCache()
            with patch.object(module.time, "monotonic", return_value=1000.0):
                cache.set("old1", 1)
                cache.set("old2", 2)
            with patch.object(module.time, "monotonic", return_value=1099.0):
                self.assertEqual(1, cache.get("old1"))
            with patch.object(module.time, "monotonic", return_value=1100.0):
                self.assertIsNone(cache.get("old1"))
                cache.set("new", 3)
                self.assertEqual(["new"], list(cache.cache))
                self.assertEqual(["new"], list(cache.timestamps))

    def test_zero_cap_means_unlimited(self):
        with dynamic_module("test_cache_unlimited", CACHE_MAX_ITEMS="0") as (module, _):
            cache = module.SimpleCache()
            for i in range(1000):
                cache.set(f"k{i}", i)
            self.assertEqual(1000, cache.stats()["total_items"])


class FileCacheRetentionTests(unittest.TestCase):
    @staticmethod
    def _write(directory, label, size, age_hours):
        """Create an authentic legacy response with a known size and modification time."""
        import hashlib
        import time

        timestamp = "20250119_143022"
        params = {"networkId": label}
        digest = hashlib.md5(json.dumps(params, sort_keys=True).encode()).hexdigest()[:8]
        path = directory / f"networks_getNetwork_{digest}_{timestamp}.json"
        envelope = {"cached_at": timestamp, "section": "networks", "method": "getNetwork",
                    "parameters": params, "data": ""}
        content = json.dumps(envelope, indent=2)
        path.write_text(content.ljust(size), encoding="utf-8")
        stamp = time.time() - age_hours * 3600
        os.utime(path, (stamp, stamp))
        return path

    def test_startup_removes_files_older_than_the_max_age(self):
        import tempfile

        with tempfile.TemporaryDirectory() as cache_dir:
            directory = Path(cache_dir)
            old = self._write(directory, "old.json", 10, age_hours=30)
            fresh = self._write(directory, "fresh.json", 10, age_hours=1)
            other = directory / "project-settings.json"
            other.write_text('{"theme":"light"}')
            lookalike = directory / "networks_getNetwork_12345678_20250119_143022.json"
            lookalike.write_text('{"data":"user settings"}')
            for path in (other, lookalike):
                os.utime(path, (0, 0))
            with patch.dict(
                os.environ,
                {"MERAKI_API_KEY": "dummy", "RESPONSE_CACHE_DIR": cache_dir},
                clear=True,
            ), fake_runtime_modules():
                module = load_script_module("meraki-mcp-dynamic.py", "test_file_cache_startup")
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())
            listed = json.loads(asyncio.run(module.list_cached_responses()))["files"]
            self.assertEqual([fresh.name], [item["filename"] for item in listed])
            cleared = json.loads(asyncio.run(module.clear_cached_files(older_than_hours=0)))
            self.assertEqual(1, cleared["deleted_count"])
            self.assertTrue(other.exists())
            self.assertTrue(lookalike.exists())

    def test_size_quota_removes_oldest_files_first(self):
        with dynamic_module(
            "test_file_cache_quota", RESPONSE_CACHE_MAX_MB="0.001", RESPONSE_CACHE_MAX_AGE_HOURS="0"
        ) as (module, directory):
            oldest = self._write(directory, "a.json", 500, age_hours=50)
            middle = self._write(directory, "b.json", 500, age_hours=5)
            newest = self._write(directory, "c.json", 500, age_hours=1)

            unrelated = directory / "inventory.json"
            unrelated.write_text(json.dumps({"notes": "x" * 3000}))
            removed = module.prune_response_cache()
            self.assertTrue(unrelated.exists())

            self.assertEqual({"expired": 0, "over_quota": 1}, removed)
            self.assertFalse(oldest.exists())
            self.assertTrue(middle.exists())
            self.assertTrue(newest.exists())

    def test_limits_of_zero_disable_pruning(self):
        with dynamic_module(
            "test_file_cache_disabled", RESPONSE_CACHE_MAX_MB="0", RESPONSE_CACHE_MAX_AGE_HOURS="0"
        ) as (module, directory):
            old = self._write(directory, "a.json", 5000, age_hours=5000)
            self.assertEqual({"expired": 0, "over_quota": 0}, module.prune_response_cache())
            self.assertTrue(old.exists())

    def test_repeat_read_regenerates_file_evicted_by_quota(self):
        from unittest.mock import Mock

        with dynamic_module("test_file_cache_refetch", MAX_RESPONSE_TOKENS="100",
                            RESPONSE_CACHE_MAX_MB="0.002") as (module, directory):
            get_network = Mock(side_effect=lambda networkId: {"id": networkId, "data": "x" * 1800})
            module.dashboard.networks.getNetwork = get_network

            def read(network):
                return json.loads(module._call_meraki_method_internal(
                    "networks", "getNetwork", {"networkId": network}))

            first = read("A")
            read("B")
            self.assertFalse(Path(first["_full_response_cached"]).exists())
            renewed = read("A")
            self.assertNotIn("_from_cache", renewed)
            self.assertEqual("A", module.load_response_from_file(renewed["_full_response_cached"])["id"])
            self.assertEqual(renewed["_full_response_cached"], read("A")["_full_response_cached"])
            self.assertEqual(3, get_network.call_count)

    def test_unwritable_cache_directory_disables_file_caching_instead_of_crashing(self):
        import tempfile

        with tempfile.TemporaryDirectory() as parent:
            blocker = Path(parent) / "not-a-directory"
            blocker.write_text("x")
            with patch.dict(
                os.environ,
                {"MERAKI_API_KEY": "dummy", "MAX_RESPONSE_TOKENS": "50",
                 "RESPONSE_CACHE_DIR": str(blocker / "cache")},
                clear=True,
            ), fake_runtime_modules():
                module = load_script_module("meraki-mcp-dynamic.py", "test_file_cache_unwritable")
                self.assertFalse(module.ENABLE_FILE_CACHING)
                rows = [{"serial": f"Q2XX-{i:04d}"} for i in range(200)]
                module.dashboard.networks = types.SimpleNamespace(getNetworkDevices=lambda networkId: rows)
                response = json.loads(module._call_meraki_method_internal(
                    "networks", "getNetworkDevices", {"networkId": "N_1"}))
                self.assertEqual(rows, response)
                self.assertFalse(json.loads(asyncio.run(module.get_mcp_config()))["file_caching_enabled"])

    def test_existing_unwritable_cache_directory_disables_file_caching(self):
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("needs a non-root POSIX user to observe directory permissions")
        import tempfile

        with tempfile.TemporaryDirectory() as parent:
            cache_dir = Path(parent) / "cache"
            cache_dir.mkdir(mode=0o500)
            try:
                with patch.dict(os.environ, {"MERAKI_API_KEY": "dummy", "RESPONSE_CACHE_DIR": str(cache_dir)},
                                clear=True), fake_runtime_modules():
                    module = load_script_module("meraki-mcp-dynamic.py", "test_file_cache_readonly_dir")
                    self.assertFalse(module.ENABLE_FILE_CACHING)
            finally:
                cache_dir.chmod(0o700)

    def test_failed_save_returns_the_full_response(self):
        with dynamic_module("test_file_cache_save_fails", MAX_RESPONSE_TOKENS="50") as (module, _):
            rows = [{"serial": f"Q2XX-{i:04d}"} for i in range(200)]
            module.dashboard.networks = types.SimpleNamespace(getNetworkDevices=lambda networkId: rows)
            with patch.object(module, "save_response_to_file", side_effect=PermissionError("denied")):
                response = json.loads(module._call_meraki_method_internal(
                    "networks", "getNetworkDevices", {"networkId": "N_1"}))
        self.assertEqual(rows, response)

    def test_saved_response_is_private_and_survives_its_own_prune(self):
        with dynamic_module(
            "test_file_cache_save", RESPONSE_CACHE_MAX_MB="0.0001", MAX_RESPONSE_TOKENS="50"
        ) as (module, directory):
            stale = self._write(directory, "stale.json", 2000, age_hours=2)
            rows = [{"serial": f"Q2XX-{i:04d}"} for i in range(200)]
            module.dashboard.networks = types.SimpleNamespace(getNetworkDevices=lambda networkId: rows)

            response = json.loads(module._call_meraki_method_internal(
                "networks", "getNetworkDevices", {"networkId": "N_1"}))

            saved = Path(response["_full_response_cached"])
            self.assertTrue(saved.exists())
            self.assertFalse(stale.exists())
            self.assertEqual(rows, module.load_response_from_file(str(saved)))
            if os.name == "posix":
                self.assertEqual(0o600, saved.stat().st_mode & 0o777)


class DiscoveryToolTests(unittest.TestCase):
    INDEX = {
        "wireless": ["getNetworkWirelessSsid", "getNetworkWirelessSsids", "updateNetworkWirelessSsid"],
        "switch": ["getDeviceSwitchPorts", "updateDeviceSwitchPort"],
        "appliance": [f"getNetworkApplianceThing{i}" for i in range(120)],
    }

    @contextmanager
    def _module(self, name):
        with dynamic_module(name) as (module, _):
            module._METHOD_INDEX = self.INDEX
            yield module

    def test_list_all_methods_without_section_returns_counts_only(self):
        with self._module("test_discovery_summary") as module:
            summary = json.loads(asyncio.run(module.list_all_methods()))
            section = json.loads(asyncio.run(module.list_all_methods("switch")))
            missing = json.loads(asyncio.run(module.list_all_methods("nope")))

        self.assertEqual({"wireless": 3, "switch": 2, "appliance": 120}, summary["sections"])
        self.assertEqual(125, summary["total_methods"])
        self.assertIn("search_methods", summary["usage"])
        self.assertEqual(self.INDEX["switch"], section["methods"])
        self.assertEqual(2, section["total_methods"])
        self.assertIn("error", missing)

    def test_search_requires_all_terms_and_can_filter_by_section(self):
        with self._module("test_discovery_search") as module:
            both = json.loads(asyncio.run(module.search_methods("update SSID")))
            ports = json.loads(asyncio.run(module.search_methods("port")))
            scoped = json.loads(asyncio.run(module.search_methods("get", section="switch")))
            empty = json.loads(asyncio.run(module.search_methods("   ")))
            bad_section = json.loads(asyncio.run(module.search_methods("get", section="nope")))

        self.assertEqual({"wireless": ["updateNetworkWirelessSsid"]}, both["results"])
        self.assertEqual(1, both["total_matches"])
        self.assertNotIn("_truncated", both)
        self.assertEqual({"switch": self.INDEX["switch"]}, ports["results"])
        self.assertEqual({"switch": ["getDeviceSwitchPorts"]}, scoped["results"])
        self.assertIn("error", empty)
        self.assertIn("error", bad_section)

    def test_search_results_are_capped_and_report_the_total(self):
        with self._module("test_discovery_limit") as module:
            default = json.loads(asyncio.run(module.search_methods("get")))
            small = json.loads(asyncio.run(module.search_methods("get", limit=3)))
            huge = json.loads(asyncio.run(module.search_methods("get", limit=100000)))

        def count(response):
            return sum(len(v) for v in response["results"].values())

        self.assertEqual(123, default["total_matches"])
        self.assertEqual(module.SEARCH_DEFAULT_LIMIT, count(default))
        self.assertTrue(default["_truncated"])
        self.assertEqual(50, default["_returned"])
        self.assertEqual({"wireless": ["getNetworkWirelessSsid", "getNetworkWirelessSsids"],
                          "switch": ["getDeviceSwitchPorts"]}, small["results"])
        self.assertEqual(123, count(huge))
        self.assertNotIn("_truncated", huge)


def sdk_dashboard(**kwargs):
    import meraki

    return meraki.DashboardAPI(api_key="dummy", suppress_logging=True, smart_flow_enabled=False, **kwargs)


def sdk_method_index(dashboard):
    return {
        section: sorted(
            name for name in dir(getattr(dashboard, section))
            if not name.startswith("_") and callable(getattr(getattr(dashboard, section), name))
        )
        for section in config.SDK_SECTIONS
    }


@unittest.skipUnless(importlib.util.find_spec("meraki"), "Meraki SDK is not installed")
class SdkIndexTests(unittest.TestCase):
    """Run against the installed SDK, whose docstrings the parameter check and search rely on."""

    @classmethod
    def setUpClass(cls):
        cls.dashboard = sdk_dashboard()
        cls.index = sdk_method_index(cls.dashboard)
        cls.search = sdk_index.MethodSearch(
            cls.index, lambda section, name: getattr(getattr(cls.dashboard, section), name))

    def test_every_parameter_the_sdk_sends_is_accepted(self):
        """A parameter missing from the docstring would be rejected although Meraki supports it."""
        import inspect
        import re

        problems = []
        for section, names in self.index.items():
            for name in names:
                method = getattr(getattr(self.dashboard, section), name)
                sent = set()
                for block in re.findall(r"_params = \[(.*?)\]", inspect.getsource(method), re.S):
                    sent |= set(re.findall(r'"([^"]+)"', block))
                accepted = sdk_index.accepted_parameters(method)
                if accepted is None or sent - set(accepted):
                    problems.append(f"{section}.{name}")
        self.assertEqual([], problems)

    def test_methods_that_cannot_send_their_parameters_are_known(self):
        import inspect
        import re

        # Consumed by the SDK's paging helpers or by special cases, not sent under their own name
        paging = {"total_pages", "direction", "event_log_end_time"}
        unsent = {}
        for section, names in self.index.items():
            for name in names:
                method = getattr(getattr(self.dashboard, section), name)
                code = inspect.getsource(method).split('"""', 2)[2]
                missing = [
                    parameter for parameter in sdk_index.accepted_parameters(method)
                    if parameter not in paging and not re.search(rf"\b{parameter}\b", code)
                ]
                if missing:
                    unsent[name] = tuple(missing)
        self.assertEqual(sdk_index.UNSENT_PARAMETERS, unsent)

    def test_unknown_parameters_are_named_with_a_suggestion(self):
        method = self.dashboard.networks.updateNetwork
        self.assertIsNone(sdk_index.unknown_parameters_error("updateNetwork", method, {"networkId": "N", "name": "x"}))
        error = sdk_index.unknown_parameters_error(
            "updateNetwork", method, {"networkId": "N", "nmae": "x", "time_zone": "UTC", "zzz": 1})
        self.assertEqual(["nmae", "time_zone", "zzz"], error["unknown_parameters"])
        self.assertEqual({"nmae": "name", "time_zone": "timeZone"}, error["did_you_mean"])
        self.assertIn("enrollmentString", error["accepted_parameters"])

    def test_everyday_phrases_find_the_right_method(self):
        for phrase, expected in {
            "wifi password": "updateNetworkWirelessSsid",
            "change ssid": "updateNetworkWirelessSsid",
            "block website": "updateNetworkApplianceContentFiltering",
            "who is connected": "getNetworkClients",
            "offline devices": "getOrganizationDevicesStatuses",
            "rename device": "updateDevice",
            "restart access point": "rebootDevice",
            "is my internet down": "getOrganizationUplinksStatuses",
            "guest wifi splash page": "getNetworkWirelessSsidSplashSettings",
            "neighbors of a device": "getDeviceLldpCdp",
            "battery level": "getOrganizationSensorReadingsLatest",
            "humidity": "getOrganizationSensorReadingsLatest",
            "blocked urls": "getNetworkApplianceContentFiltering",
            "renaming a network": "updateNetwork",
        }.items():
            with self.subTest(phrase=phrase):
                self.assertIn(expected, [name for _, name in self.search.related(phrase)[:10]])
        for phrase in ("who changed the config", "config change history", "what changed yesterday"):
            with self.subTest(phrase=phrase):
                self.assertEqual("getOrganizationConfigurationChanges", self.search.related(phrase)[0][1])
        self.assertEqual([], self.search.related("xyzzy"))
        self.assertEqual([], self.search.related("!?"))
        # Deletions rank below the same method for reading, unless asked for
        names = [name for _, name in self.search.related("who changed the config")]
        self.assertNotIn("deleteOrganizationConfigTemplate", names)
        self.assertEqual("deleteNetworkWirelessSsidIdentityPsk", self.search.related("remove a wifi identity psk")[0][1])
        self.assertEqual({"switch"}, {section for section, _ in self.search.related("wifi port", "switch")})


@unittest.skipUnless(importlib.util.find_spec("meraki"), "Meraki SDK is not installed")
class DynamicServerSdkTests(unittest.TestCase):
    """The dynamic server on top of the real SDK, with its HTTP requests recorded."""

    @contextmanager
    def _module(self, read_only="false", responses=None, **env):
        import httpx

        requests = []

        def respond(request):
            requests.append((request.method, request.url.path, request.content))
            status, body = (responses or {}).get(request.url.path.removeprefix("/api/v1"), (200, {"ok": True}))
            return httpx.Response(status, json=body)

        with patch.dict(
            os.environ,
            {"MERAKI_API_KEY": "dummy", "READ_ONLY_MODE": read_only, "ENABLE_FILE_CACHING": "false", **env},
            clear=True
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_real_sdk")
            sys.modules.pop("meraki")
            module.dashboard = sdk_dashboard()
            module._METHOD_INDEX = sdk_method_index(module.dashboard)
            module._method_search = sdk_index.MethodSearch(
                module._METHOD_INDEX, lambda section, name: getattr(getattr(module.dashboard, section), name))
            module.dashboard._session._client = httpx.Client(transport=httpx.MockTransport(respond))
            yield module, requests

    @staticmethod
    def _preview(module, section, method, params):
        return json.loads(asyncio.run(module.preview_change(section, method, params)))

    def test_preview_compares_with_fresh_settings_and_changes_nothing(self):
        responses = {"/networks/N": (200, {"id": "N", "name": "old", "timeZone": "UTC"})}
        for read_only in ("true", "false"):
            with self.subTest(read_only=read_only), self._module(read_only, responses) as (module, requests):
                module._call_meraki_method_internal("networks", "getNetwork", {"networkId": "N"})  # now cached
                params = {"networkId": "N", "name": "new", "timeZone": "UTC"}
                preview = self._preview(module, "networks", "updateNetwork", params)
                self.assertEqual({"name": {"current": "old", "proposed": "new"}}, preview["changes"])
                self.assertEqual({"networkId": "N"}, preview["target"])
                self.assertEqual(read_only == "true", "read_only_mode" in preview)
                deletion = self._preview(module, "networks", "deleteNetwork",
                                         {"networkId": "N", "confirm_destructive_action": True})
                self.assertEqual("old", deletion["will_be_deleted"]["name"])
                self.assertEqual(["GET"] * 3, [method for method, _, _ in requests])

    def test_preview_finds_entries_that_can_only_be_listed(self):
        responses = {"/organizations/1/admins": (200, [{"id": "7", "name": "a"}, {"id": "8", "name": "b"}])}
        with self._module(responses=responses, MERAKI_ORG_ID="1") as (module, _):
            preview = self._preview(module, "organizations", "updateOrganizationAdmin", {"adminId": "8", "name": "c"})
            self.assertEqual({"name": {"current": "b", "proposed": "c"}}, preview["changes"])
            missing = self._preview(module, "organizations", "deleteOrganizationAdmin", {"adminId": "9"})
            self.assertEqual("The target of this change was not found", missing["error"])

    def test_preview_reports_what_it_cannot_do(self):
        responses = {"/networks/N": (404, {"errors": ["Not found"]})}
        with self._module(responses=responses) as (module, requests):
            created = self._preview(module, "organizations", "createOrganizationNetwork",
                                    {"organizationId": "1", "name": "n", "productTypes": ["switch"]})
            self.assertFalse(created["comparison_available"])
            self.assertEqual({"nmae": "name"}, self._preview(
                module, "networks", "updateNetwork", {"networkId": "N", "nmae": "x"})["did_you_mean"])
            self.assertEqual(["networkId"], self._preview(
                module, "networks", "updateNetwork", {"name": "x"})["missing_required_parameters"])
            self.assertIn("error", self._preview(module, "networks", "getNetwork", {"networkId": "N"}))
            self.assertEqual([], requests)
            # The module was loaded with a stand-in for the SDK, whose exceptions differ from the real ones
            with patch.object(module.meraki, "exceptions", sys.modules["meraki.exceptions"]):
                failed = self._preview(module, "networks", "updateNetwork", {"networkId": "N", "name": "x"})
            self.assertEqual("Could not read the current settings", failed["error"])

    def test_preview_of_any_write_only_reads(self):
        with self._module(responses={}) as (module, requests):
            compared = {"update": [0, 0], "delete": [0, 0]}
            for section, names in module._METHOD_INDEX.items():
                for name in names:
                    if config.is_read_only_operation(name) or name in sdk_index.UNSENT_PARAMETERS:
                        continue
                    method = getattr(getattr(module.dashboard, section), name)
                    params = {key: "1" for key in change_preview._required(method)}
                    self._preview(module, section, name, params)
                    if name[:6] in compared:
                        source = change_preview.find_current_settings(
                            getattr(module.dashboard, section), name, params)
                        compared[name[:6]][source is not None] += 1
            self.assertEqual({"GET"}, {method for method, _, _ in requests})
            for verb, (without, with_settings) in compared.items():
                self.assertGreater(with_settings, 5 * without, verb)

    def test_misspelled_parameters_never_reach_meraki(self):
        with self._module() as (module, requests):
            def call(method, params):
                return json.loads(module._call_meraki_method_internal("networks", method, params))

            self.assertEqual({"nmae": "name"}, call("updateNetwork", {"networkId": "N", "nmae": "x"})["did_you_mean"])
            self.assertEqual("Unknown parameters", call("getNetworkClients", {"networkId": "N", "statues": []})["error"])
            self.assertIn("next to parameters", call("getNetworkClients", {"networkId": "N", "fields": ["ip"]})["hint"])
            # Not asked to confirm a call that cannot work
            self.assertEqual("Unknown parameters", call("deleteNetwork", {"networkID": "N"})["error"])
            response = json.loads(module._call_meraki_method_internal(
                "wireless", "deleteOrganizationWirelessSsidsProfilesAssignments",
                {"organizationId": "1", "ssid": {"number": 0}}))
            self.assertEqual(["ssid", "network"], response["unsent_parameters"])
            self.assertEqual([], requests)

            self.assertEqual({"ok": True}, call("updateNetwork", {"networkId": "N", "name": "x"}))
            self.assertEqual([("PUT", "/api/v1/networks/N", b'{"name":"x"}')], requests)

    def test_read_only_mode_is_reported_before_unknown_parameters(self):
        with self._module(read_only="true") as (module, requests):
            response = json.loads(module._call_meraki_method_internal("networks", "updateNetwork", {"nmae": "x"}))
            self.assertIn("READ_ONLY_MODE", response["error"])
            self.assertEqual([], requests)

    def test_search_falls_back_to_related_methods(self):
        with self._module() as (module, _):
            def search(*args, **kwargs):
                return json.loads(asyncio.run(module.search_methods(*args, **kwargs)))

            related = search("block website")
            self.assertTrue(related["_related"])
            self.assertIn("updateNetworkApplianceContentFiltering", [match["method"] for match in related["results"]])
            many = search("who is connected")
            self.assertLessEqual(len(many["results"]), module.SEARCH_RELATED_LIMIT)
            self.assertNotIn("_related", search("delete a network"))
            self.assertIn("deleteNetwork", search("delete a network")["results"]["networks"])
            self.assertEqual(0, search("xyzzy")["total_matches"])

    def test_method_info_lists_optional_parameters(self):
        with self._module() as (module, _):
            info = json.loads(asyncio.run(module.get_method_info("networks", "updateNetwork")))
            self.assertEqual(["networkId"], list(info["parameters"]))
            self.assertIn("timeZone", info["optional_parameters"])


class CompareSettingsTests(unittest.TestCase):
    RULES = [
        {"comment": "web", "policy": "allow", "destPort": "443", "syslogEnabled": True},
        {"comment": "dns", "policy": "allow", "destPort": "53", "syslogEnabled": False},
        {"comment": "Default rule", "policy": "allow", "destPort": "Any", "syslogEnabled": False},
    ]

    def _compare(self, current, proposed):
        return change_preview.compare_settings(current, proposed)

    def test_only_differences_are_changes(self):
        result = self._compare(
            {"name": "old", "vlan": 10, "enabled": True, "notes": None},
            {"name": "new", "vlan": "10", "enabled": True, "notes": "x", "psk": "s"})
        self.assertEqual({
            "changes": {"name": {"current": "old", "proposed": "new"}, "notes": {"current": None, "proposed": "x"}},
            "already_set": ["vlan", "enabled"],
            "current_value_unknown": {"psk": "s"},
        }, result)
        # True and 1 are not the same setting value
        self.assertIn("a", self._compare({"a": True}, {"a": 1})["changes"])

    def test_nested_settings(self):
        result = self._compare({"lan": {"ip": "1", "mask": 24}}, {"lan": {"ip": "2"}})
        self.assertEqual({"lan.ip": {"current": "1", "proposed": "2"}}, result["changes"])
        self.assertEqual(["lan.mask"], result["nested_settings_left_out"])

    def test_entries_lost_from_a_replaced_list_are_shown(self):
        new = {"comment": "ssh", "policy": "deny", "destPort": "22", "syslogEnabled": False}
        changes = self._compare({"rules": self.RULES}, {"rules": [new]})["changes"]
        self.assertEqual({"rules": {"removed": self.RULES[:2], "added": [new], "kept_entries": 0}}, changes)
        self.assertEqual(self.RULES[:2], self._compare({"rules": self.RULES}, {"rules": []})["changes"]["rules"]["removed"])
        # Leaving out the default rule, which Meraki adds itself, is not a change
        self.assertEqual({}, self._compare({"rules": self.RULES}, {"rules": self.RULES[:2]})["changes"])
        self.assertEqual({}, self._compare({"rules": self.RULES}, {"rules": self.RULES})["changes"])

    def test_reordered_and_shortened_entries_are_shown(self):
        web, dns, _ = self.RULES
        self.assertEqual({"reordered": True, "kept_entries": 2},
                         self._compare({"rules": self.RULES}, {"rules": [dns, web]})["changes"]["rules"])
        short = {"comment": "web", "policy": "allow", "destPort": 443}
        self.assertEqual({"settings_left_out_of_kept_entries": ["syslogEnabled"], "kept_entries": 2},
                         self._compare({"rules": self.RULES}, {"rules": [short, dns]})["changes"]["rules"])
        self.assertEqual({"removed": ["a"], "added": ["c"], "kept_entries": 1},
                         self._compare({"tags": ["a", "b"]}, {"tags": ["b", "c"]})["changes"]["tags"])


class SelectFieldsTests(unittest.TestCase):
    DEVICE = {"serial": "Q1", "name": "sw", "lan": {"ip": "10.0.0.1", "mask": 24},
              "ports": [{"id": 1, "up": True}, {"id": 2, "up": False}]}

    def test_nested_objects_and_lists(self):
        self.assertEqual(
            ([{"serial": "Q1", "lan": {"ip": "10.0.0.1"}, "ports": [{"id": 1}, {"id": 2}]}], []),
            config.select_fields([self.DEVICE], ["serial", "lan.ip", "ports.id"]))
        # Asking for an object as well as something inside it returns the whole object
        for fields in (["lan", "lan.ip"], ["lan.ip", "lan"]):
            self.assertEqual(({"lan": self.DEVICE["lan"]}, []), config.select_fields(self.DEVICE, fields))

    def test_missing_fields_are_reported(self):
        selected, not_found = config.select_fields([self.DEVICE], ["name", "nmae", "lan.gateway"])
        self.assertEqual("sw", selected[0]["name"])
        self.assertEqual(["nmae", "lan.gateway"], not_found)
        # Present in one item is enough, and an empty value says nothing about the names inside it
        self.assertEqual([], config.select_fields([{"a": 1}, {"b": 2}], ["a", "b"])[1])
        self.assertEqual([], config.select_fields([{"lan": None, "ports": []}], ["lan.ip", "ports.id"])[1])
        self.assertEqual(([], []), config.select_fields([], ["anything"]))

    def test_wrapped_lists_keep_their_paging_details(self):
        data = {"items": [self.DEVICE], "meta": {"counts": 1}}
        self.assertEqual(({"items": [{"serial": "Q1"}], "meta": {"counts": 1}}, []),
                         config.select_fields(data, ["serial"]))
        self.assertEqual(({"items": [{"serial": "Q1"}]}, []), config.select_fields(data, ["items.serial"]))

    def test_every_listed_name_can_be_selected(self):
        names = config.field_names([self.DEVICE])
        self.assertIn("ports.up", names)
        self.assertEqual("serial", names[0])
        self.assertEqual([], config.select_fields([self.DEVICE], names)[1])


class FieldSelectionToolTests(unittest.TestCase):
    @contextmanager
    def _module(self, result, **env):
        import tempfile

        with tempfile.TemporaryDirectory() as cache_dir, patch.dict(
            os.environ,
            {"MERAKI_API_KEY": "dummy", "MAX_RESPONSE_TOKENS": "500", "RESPONSE_CACHE_DIR": cache_dir, **env},
            clear=True,
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_fields")
            calls = []

            def get_devices(organizationId, total_pages=1):
                calls.append(organizationId)
                return result

            module.dashboard.organizations = types.SimpleNamespace(getOrganizationDevices=get_devices)
            yield module, calls

    @staticmethod
    def _run(coroutine):
        return json.loads(asyncio.run(coroutine))

    def test_large_list_fits_and_is_fetched_once(self):
        devices = [{"serial": f"Q{i}", "name": f"d{i}", "notes": "x" * 200} for i in range(40)]
        for env in ({}, {"ENABLE_FILE_CACHING": "false"}):
            with self.subTest(env=env), self._module(devices, **env) as (module, calls):
                names = self._run(module.getOrganizationDevices("1", fields=["name"]))
                self.assertEqual([{"name": d["name"]} for d in devices], names)
                serials = self._run(module.getOrganizationDevices("1", fields=["serial"]))
                self.assertEqual([{"serial": d["serial"]} for d in devices], serials)
                self.assertEqual(["1"], calls)
        with self._module(devices) as (module, calls):
            truncated = self._run(module.getOrganizationDevices("1"))
            self.assertTrue(truncated["_response_truncated"])
            self.assertEqual(40, len(self._run(module.getOrganizationDevices("1", fields=["name"]))))
            path = truncated["_full_response_cached"]
            page = self._run(module.get_cached_response(path, limit=2, fields=["name"]))
            self.assertEqual([{"name": "d0"}, {"name": "d1"}], page["data"])
            self.assertIn("fields=['name']", page["_hints"]["next_page"])
            self.assertEqual("None of the requested fields are in the response",
                             self._run(module.get_cached_response(path, fields=["nope"]))["error"])
            # The full response is still what a call without fields returns
            self.assertTrue(self._run(module.getOrganizationDevices("1"))["_response_truncated"])
            self.assertEqual(["1"], calls)
            os.remove(path)
            self.assertEqual(40, len(self._run(module.getOrganizationDevices("1", fields=["name"]))))
            self.assertEqual(["1", "1"], calls)

    def test_selection_that_is_still_too_large_is_truncated(self):
        devices = [{"serial": f"Q{i}", "notes": "x" * 200} for i in range(40)]
        with self._module(devices) as (module, _):
            text = asyncio.run(module.getOrganizationDevices("1", fields=["notes"]))
            self.assertLessEqual(len(text), module.MAX_RESPONSE_CHARS)
            response = json.loads(text)
            self.assertTrue(response["_response_truncated"])
            self.assertEqual(40, response["_total_items"])
            self.assertNotIn("serial", response["_preview"][0])

    def test_wrong_names_list_the_available_ones(self):
        with self._module([{"serial": "Q1", "name": "a"}]) as (module, _):
            error = self._run(module.getOrganizationDevices("1", fields=["nmae"]))
            self.assertEqual(["serial", "name"], error["available_fields"])
            partial = self._run(module.getOrganizationDevices("1", fields=["name", "zzz"]))
            self.assertEqual((["zzz"], [{"name": "a"}]), (partial["_fields_not_found"], partial["data"]))

    def test_errors_are_not_mistaken_for_data(self):
        with self._module([]) as (module, _):
            response = self._run(module.call_meraki_api_read("organizations", "getNothing", {}, fields=["name"]))
            self.assertIn("not found", response["error"])
            self.assertEqual([], self._run(module.getOrganizationDevices("1", fields=["name"])))

    def test_client_list_keeps_its_note(self):
        with self._module([]) as (module, _):
            clients = config.ClientList([{"id": "k1", "mac": "m1", "ip": "i1"}])
            module.dashboard.networks = types.SimpleNamespace(getNetworkClients=lambda networkId, **kwargs: clients)
            with patch.object(module, "fetch_network_clients", lambda *args, **kwargs: clients):
                for fields in (["mac"], ["mac", "zzz"]):
                    response = self._run(module.getNetworkClients("N", fields=fields))
                    self.assertEqual([{"mac": "m1"}], response["clients"])
                    self.assertIn("_note", response)

    def test_clients_can_pass_fields_through_the_protocol(self):
        with patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "ENABLE_FILE_CACHING": "false"}, clear=True
        ), fake_meraki_module():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_fields_protocol")
            module.dashboard.organizations = types.SimpleNamespace(
                getOrganizationDevices=lambda organizationId: [{"serial": "Q1", "name": "a"}])
            for fields in (["name"], '["name"]'):  # some clients send lists as JSON text
                result = asyncio.run(module.mcp.call_tool("call_meraki_api_read", {
                    "section": "organizations", "method": "getOrganizationDevices",
                    "parameters": {"organizationId": "1"}, "fields": fields}))
                self.assertIn('[{\\"name\\":\\"a\\"}]', json.dumps(result, default=lambda o: o.model_dump()))


class CompactOutputTests(unittest.TestCase):
    def test_to_json_is_compact_and_round_trips(self):
        data = {"a": [1, 2, {"b": None}], "c": "x y", "d": True}
        text = config.to_json(data)
        self.assertEqual('{"a":[1,2,{"b":null}],"c":"x y","d":true}', text)
        self.assertEqual(data, json.loads(text))

    def test_guard_payloads_are_compact(self):
        blocked = config.guard_write_operation("deleteNetwork", read_only_mode=True)
        self.assertNotIn("\n", blocked)
        self.assertEqual("deleteNetwork", json.loads(blocked)["method"])

    def test_dynamic_responses_are_compact_and_within_the_token_budget(self):
        rows = [{"serial": f"Q2XX-{i:04d}", "name": f"ap{i}", "tags": ["a", "b"]} for i in range(40)]
        compact_chars = len(config.to_json(rows))
        # Budget sits between the compact and the indented size of this response
        self.assertLess(compact_chars, len(json.dumps(rows, indent=2)) - 400)
        budget_tokens = compact_chars // 4 + 50
        with patch.dict(
            os.environ,
            {"MERAKI_API_KEY": "dummy", "ENABLE_FILE_CACHING": "true",
             "MAX_RESPONSE_TOKENS": str(budget_tokens)},
            clear=True,
        ), fake_runtime_modules():
            import tempfile

            with tempfile.TemporaryDirectory() as cache_dir, patch.dict(
                os.environ, {"RESPONSE_CACHE_DIR": cache_dir}
            ):
                module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_compact")
                module.dashboard.networks = types.SimpleNamespace(getNetworkDevices=lambda networkId: rows)
                raw = module._call_meraki_method_internal(
                    "networks", "getNetworkDevices", {"networkId": "N_1"})
                error = module._call_meraki_method_internal("nope", "getX", {})
                info = asyncio.run(module.get_mcp_config())

        self.assertEqual(rows, json.loads(raw))
        self.assertEqual(config.to_json(rows), raw)
        self.assertLessEqual(module.estimate_token_count(raw), budget_tokens)
        for text in (raw, error, info):
            self.assertNotIn("\n", text)

    def test_manual_responses_are_compact(self):
        with patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "MERAKI_ORG_ID": "1"}, clear=True
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp.py", "test_manual_compact")
            module.dashboard.networks.getNetwork = lambda network_id: {"id": network_id, "tags": ["a"]}
            raw = module.get_network_details("N_1")
        self.assertEqual('{"id":"N_1","tags":["a"]}', raw)


class HttpAuthTests(unittest.TestCase):
    TOKEN = "t" * 40

    @staticmethod
    def _call(middleware, scope):
        """Run an ASGI app on a scope; return (sent messages, whether the inner app ran)."""
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        asyncio.run(middleware(scope, receive, send))
        return sent

    def _middleware(self):
        calls = []

        async def inner(scope, receive, send):
            calls.append(scope["type"])
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        return config.BearerTokenMiddleware(inner, self.TOKEN), calls

    def _http(self, *headers):
        return {"type": "http", "method": "POST", "path": "/mcp", "headers": list(headers)}

    def test_requests_without_the_right_token_are_rejected(self):
        for headers in [
            (),
            ((b"authorization", b"Bearer wrong"),),
            ((b"authorization", b"Basic " + self.TOKEN.encode()),),
            ((b"authorization", self.TOKEN.encode()),),
            ((b"authorization", b"Bearer " + self.TOKEN.encode() + b"x"),),
            ((b"x-api-key", self.TOKEN.encode()),),
        ]:
            with self.subTest(headers=headers):
                middleware, calls = self._middleware()
                sent = self._call(middleware, self._http(*headers))
                self.assertEqual([], calls)
                self.assertEqual(401, sent[0]["status"])
                self.assertIn((b"www-authenticate", b'Bearer realm="meraki-magic-mcp"'), sent[0]["headers"])
                self.assertEqual("unauthorized", json.loads(sent[1]["body"])["error"])

    def test_requests_with_the_token_reach_the_app(self):
        for value in [b"Bearer ", b"bearer ", b"BEARER  "]:
            with self.subTest(value=value):
                middleware, calls = self._middleware()
                sent = self._call(middleware, self._http((b"Authorization", value + self.TOKEN.encode())))
                self.assertEqual(["http"], calls)
                self.assertEqual(200, sent[0]["status"])

    def test_lifespan_passes_through_and_websockets_are_closed(self):
        middleware, calls = self._middleware()
        self._call(middleware, {"type": "lifespan"})
        self.assertEqual(["lifespan"], calls)

        middleware, calls = self._middleware()
        sent = self._call(middleware, {"type": "websocket", "path": "/mcp", "headers": []})
        self.assertEqual([], calls)
        self.assertEqual([{"type": "websocket.close", "code": 1008}], sent)

    def test_empty_token_is_rejected(self):
        with self.assertRaises(ValueError):
            config.BearerTokenMiddleware(lambda *args: None, "")

    def test_auth_token_is_read_from_the_environment(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(config.get_auth_token())
        with patch.dict(os.environ, {"MCP_AUTH_TOKEN": "   "}, clear=True):
            self.assertIsNone(config.get_auth_token())
        with patch.dict(os.environ, {"MCP_AUTH_TOKEN": " abc "}, clear=True):
            self.assertEqual("abc", config.get_auth_token())

    def test_security_warnings(self):
        self.assertEqual([], config.http_security_warnings("127.0.0.1", None))
        self.assertEqual([], config.http_security_warnings("0.0.0.0", self.TOKEN))
        exposed = config.http_security_warnings("0.0.0.0", None)
        self.assertEqual(1, len(exposed))
        self.assertIn("without authentication", exposed[0])
        weak = config.http_security_warnings("127.0.0.1", "short")
        self.assertEqual(1, len(weak))
        self.assertIn("shorter than", weak[0])

    def test_both_launchers_secure_http_and_sse_for_each_server(self):
        if not fastmcp_available():
            self.skipTest("mcp is not installed")
        from fastmcp.cli.run import run_v1_server_async
        from starlette.testclient import TestClient

        initialize = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}},
        }
        accept = {"Accept": "application/json, text/event-stream"}
        for filename in ("meraki-mcp.py", "meraki-mcp-dynamic.py"):
            for transport in ("http", "sse"):
                for launcher in ("module", "cli"):
                    with self.subTest(filename=filename, transport=transport, launcher=launcher), patch.dict(
                        os.environ,
                        {"MERAKI_API_KEY": "dummy", "MCP_AUTH_TOKEN": self.TOKEN,
                         "MCP_TRANSPORT": transport if launcher == "module" else "stdio",
                         "ENABLE_FILE_CACHING": "false"}, clear=True
                    ), fake_meraki_module():
                        module = load_script_module(filename, "test_transport_server")
                        if launcher == "cli":
                            # Exercise FastMCP's real launcher up to handing its ASGI app to uvicorn.
                            with patch("uvicorn.Server.serve", autospec=True) as serve:
                                asyncio.run(run_v1_server_async(module.mcp, transport=transport))
                            app = serve.await_args.args[0].config.app
                        else:
                            app = module.app
                        with TestClient(app, base_url="http://127.0.0.1:8000") as client:
                            if transport == "http":
                                self.assertEqual(401, client.post("/mcp", json=initialize, headers=accept).status_code)
                                client.headers["Authorization"] = f"Bearer {self.TOKEN}"
                                response = client.post("/mcp", json=initialize, headers=accept)
                                self.assertEqual(200, response.status_code)
                                self.assertIn('"serverInfo"', response.text)
                            else:
                                self.assertEqual(401, client.get("/sse").status_code)
                                self.assertEqual(401, client.post("/messages/").status_code)
                                client.headers["Authorization"] = f"Bearer {self.TOKEN}"
                                # The SSE message handler requires a session ID after authentication.
                                self.assertEqual(400, client.post("/messages/").status_code)


    def test_exposed_http_without_a_token_is_refused(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIn("refusing", config.missing_auth_error("0.0.0.0", None))
            self.assertIn("refusing", config.missing_auth_error("192.168.1.5", None))
            self.assertIsNone(config.missing_auth_error("0.0.0.0", self.TOKEN))
            for host in config.LOOPBACK_HOSTS:
                self.assertIsNone(config.missing_auth_error(host, None))
        with patch.dict(os.environ, {"MCP_ALLOW_UNAUTHENTICATED": "true"}, clear=True):
            self.assertIsNone(config.missing_auth_error("0.0.0.0", None))

    def test_servers_exit_when_exposed_without_a_token(self):
        if not fastmcp_available():
            self.skipTest("mcp is not installed")
        for filename in ("meraki-mcp.py", "meraki-mcp-dynamic.py"):
            for transport in ("http", "sse"):
                with self.subTest(filename=filename, transport=transport), patch.dict(
                    os.environ,
                    {"MERAKI_API_KEY": "dummy", "MCP_TRANSPORT": transport, "MCP_HOST": "0.0.0.0",
                     "ENABLE_FILE_CACHING": "false"}, clear=True
                ), fake_meraki_module():
                    with self.assertRaises(SystemExit):
                        load_script_module(filename, "test_exposed_server")


class DeploymentDefaultsTests(unittest.TestCase):
    def test_container_runs_as_an_unprivileged_user(self):
        import re

        dockerfile = (ROOT / "Dockerfile").read_text()
        users = re.findall(r"^USER\s+(\S+)", dockerfile, flags=re.M)
        self.assertTrue(users, "Dockerfile must set USER")
        self.assertNotIn(users[-1], ("root", "0"))
        for module in ("meraki_change_preview.py", "meraki_mcp_config.py", "meraki_mcp_server.py", "meraki_sdk_index.py"):
            self.assertIn(module, dockerfile)

    def test_compose_publishes_on_loopback_by_default_and_requires_the_token(self):
        compose = (ROOT / "docker-compose.yml").read_text()
        self.assertIn('"${MCP_PUBLISH_HOST:-127.0.0.1}:8000:8000"', compose)
        self.assertIn("MCP_AUTH_TOKEN: ${MCP_AUTH_TOKEN:?", compose)
        for name, default in (("RESPONSE_CACHE_MAX_AGE_HOURS", 24), ("RESPONSE_CACHE_MAX_MB", 100)):
            self.assertIn(f"{name}: ${{{name}:-{default}}}", compose)

    def test_documented_docker_run_commands_publish_on_loopback(self):
        import re

        install = (ROOT / "INSTALL.md").read_text()
        self.assertEqual([], re.findall(r"-p 8000:8000", install))


class ManualServerThreadingTests(unittest.TestCase):
    def test_every_manual_tool_is_registered_as_async(self):
        if not fastmcp_available():
            self.skipTest("mcp is not installed")
        with patch.dict(os.environ, {"MERAKI_API_KEY": "dummy"}, clear=True), fake_meraki_module():
            module = load_script_module("meraki-mcp.py", "test_manual_async_tools")
            tools = module.mcp._tool_manager.list_tools()
            self.assertGreater(len(tools), 50)
            blocking = sorted(tool.name for tool in tools if not tool.is_async)
            self.assertEqual([], blocking)

    def test_sync_tool_runs_off_the_event_loop_thread(self):
        import threading

        if not fastmcp_available():
            self.skipTest("mcp is not installed")
        with patch.dict(os.environ, {"MERAKI_API_KEY": "dummy"}, clear=True), fake_meraki_module():
            module = load_script_module("meraki-mcp.py", "test_manual_threaded_call")
            sdk_threads = []

            def get_network(network_id):
                sdk_threads.append(threading.get_ident())
                return {"id": network_id}

            module.dashboard.networks.getNetwork = get_network

            async def call():
                loop_thread = threading.get_ident()
                result = await module.mcp.call_tool("get_network_details", {"network_id": "N_1"})
                return loop_thread, result

            loop_thread, result = asyncio.run(call())

        self.assertEqual(1, len(sdk_threads))
        self.assertNotEqual(loop_thread, sdk_threads[0])
        self.assertIn("N_1", json.dumps(result, default=str))
        # The function stays directly callable and synchronous
        self.assertEqual({"id": "N_2"}, json.loads(module.get_network_details("N_2")))


class DynamicServerCacheTests(unittest.TestCase):
    def test_cache_hit_does_not_modify_the_stored_entry(self):
        with patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "ENABLE_FILE_CACHING": "false"}, clear=True
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_cache_copy")
            result = {"id": "N_1", "name": "net"}
            calls = []
            module.dashboard.networks = types.SimpleNamespace(
                getNetwork=lambda networkId: calls.append(networkId) or result
            )

            first = json.loads(module._call_meraki_method_internal("networks", "getNetwork", {"networkId": "N_1"}))
            second = json.loads(module._call_meraki_method_internal("networks", "getNetwork", {"networkId": "N_1"}))
            third = json.loads(module._call_meraki_method_internal("networks", "getNetwork", {"networkId": "N_1"}))

            self.assertEqual(["N_1"], calls)
            self.assertEqual({"id": "N_1", "name": "net"}, first)
            self.assertEqual({"id": "N_1", "name": "net", "_from_cache": True}, second)
            self.assertEqual(second, third)
            self.assertEqual({"id": "N_1", "name": "net"}, result)
            self.assertEqual([{"id": "N_1", "name": "net"}], list(module.cache.cache.values()))

    def test_pagination_notice_does_not_modify_the_sdk_result(self):
        with patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "ENABLE_FILE_CACHING": "false"}, clear=True
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_pagination_copy")
            result = {"items": [1, 2, 3]}
            seen = []
            module.dashboard.networks = types.SimpleNamespace(
                getNetworkEvents=lambda networkId, perPage: seen.append(perPage) or result
            )

            response = json.loads(module._call_meraki_method_internal(
                "networks", "getNetworkEvents", {"networkId": "N_1", "perPage": 5000}))
            cached = json.loads(module._call_meraki_method_internal(
                "networks", "getNetworkEvents", {"networkId": "N_1", "perPage": 5000}))

            self.assertEqual([module.MAX_PER_PAGE], seen)
            self.assertTrue(response["_pagination_limited"])
            self.assertEqual([1, 2, 3], response["items"])
            self.assertTrue(cached["_pagination_limited"])
            self.assertTrue(cached["_from_cache"])
            self.assertEqual({"items": [1, 2, 3]}, result)


    def test_any_write_clears_cached_reads_of_every_section(self):
        with patch.dict(
            os.environ,
            {"MERAKI_API_KEY": "dummy", "READ_ONLY_MODE": "false", "ENABLE_FILE_CACHING": "false"}, clear=True
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_cross_section")
            devices = ["Q1"]

            def claim(networkId, serials):
                devices.extend(serials)
                raise TimeoutError("applied, but the response was lost")

            module.dashboard.organizations = types.SimpleNamespace(
                getOrganizationDevices=lambda organizationId: list(devices))
            module.dashboard.networks = types.SimpleNamespace(claimNetworkDevices=claim)

            def read():
                return json.loads(module._call_meraki_method_internal(
                    "organizations", "getOrganizationDevices", {"organizationId": "1"}))

            self.assertEqual(["Q1"], read())
            module._call_meraki_method_internal(
                "networks", "claimNetworkDevices", {"networkId": "N_1", "serials": ["Q2"]})
            self.assertEqual(["Q1", "Q2"], read())

    def test_read_overlapping_a_write_is_not_cached(self):
        with patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "ENABLE_FILE_CACHING": "false"}, clear=True
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_overlap")
            # A write finishing while the read is in flight clears the cache
            module.dashboard.networks = types.SimpleNamespace(
                getNetwork=lambda networkId: module.cache.clear() or {"name": "old"})
            module._call_meraki_method_internal("networks", "getNetwork", {"networkId": "N_1"})
            self.assertEqual({}, module.cache.cache)

    def test_common_list_tools_request_every_page(self):
        with patch.dict(
            os.environ,
            {"MERAKI_API_KEY": "dummy", "MERAKI_ORG_ID": "1", "ENABLE_FILE_CACHING": "false"}, clear=True
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_all_pages")
            asyncio.run(module.getOrganizationDevices())
            asyncio.run(module.getOrganizationNetworks())
            self.assertEqual(["all"] * 2, [call["kwargs"]["total_pages"] for call in module.dashboard.calls])

    def test_client_lists_use_small_pages_and_say_they_may_be_incomplete(self):
        import tempfile

        clients = [{"id": f"k{i}", "description": "x" * 50} for i in range(400)]
        for count, truncated in [(3, False), (400, True)]:
            with self.subTest(count=count), tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"MERAKI_API_KEY": "dummy", "RESPONSE_CACHE_DIR": directory}, clear=True
            ), fake_runtime_modules():
                seen = []

                def fake(networkId, **kwargs):
                    seen.append(kwargs)
                    return clients[:count]

                module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_clients")
                module.clients_dashboard.networks.getNetworkClients = fake
                response = json.loads(asyncio.run(module.getNetworkClients("N_1")))
                self.assertEqual([{"timespan": 86400, "perPage": 25, "total_pages": 10}], seen)
                self.assertIn("may be incomplete", response["_note"])
                self.assertEqual(truncated, "_full_response_cached" in response)
                if not truncated:
                    self.assertEqual(clients[:count], response["clients"])

                manual = load_script_module("meraki-mcp.py", "test_manual_clients")
                manual.clients_dashboard.networks.getNetworkClients = fake
                response = json.loads(manual.get_clients("N_1"))
                self.assertEqual(seen[0], seen[1])
                self.assertIn("may be incomplete", response["_note"])
                self.assertEqual(count, len(response["clients"]))

    def _stalling_clients(self, statuses, calls):
        """The real SDK method, answering each request with the next entry: clients or an HTTP error."""
        import httpx
        import meraki

        def respond(request):
            calls.append(dict(request.url.params))
            answer = statuses[len(calls) - 1]
            if isinstance(answer, int):
                return httpx.Response(answer, json={"errors": ["failed"]})
            link = f'<{request.url.copy_set_param("startingAfter", len(calls))}>; rel="next"'
            return httpx.Response(200, json=[{"id": i} for i in answer], headers={"Link": link})

        sdk = meraki.DashboardAPI(api_key="dummy", suppress_logging=True, smart_flow_enabled=False,
                                  **config.CLIENTS_SDK_OPTIONS)
        headers = sdk._session._client.headers
        sdk._session._client = httpx.Client(transport=httpx.MockTransport(respond), headers=headers)
        sdk._session._sleep = lambda seconds: None
        return sdk.networks.getNetworkClients

    def test_failed_client_page_keeps_earlier_pages_and_falls_back(self):
        import meraki

        def fetch(statuses):
            calls = []
            clients = config.fetch_network_clients(
                self._stalling_clients(statuses, calls), "N_1", perPage=25, total_pages=3, statuses=["Online"])
            return [c["id"] for c in clients], clients.page_failed, calls

        ids, failed, calls = fetch([["a", "b"], ["c"], ["d"]])
        self.assertEqual((["a", "b", "c", "d"], False, 3), (ids, failed, len(calls)))

        ids, failed, calls = fetch([["a", "b"], 504, ["b", "z"]])
        self.assertEqual((["a", "b", "z"], True, 3), (ids, failed, len(calls)))
        self.assertEqual("100", calls[2]["perPage"])
        self.assertNotIn("startingAfter", calls[2])
        self.assertEqual("Online", calls[2]["statuses[]"])

        self.assertEqual((["a"], True), fetch([["a"], 504, 504])[:2])
        self.assertEqual((["z"], True), fetch([504, ["z"]])[:2])
        for statuses in [[504, 504], [404]]:
            with self.subTest(statuses=statuses), self.assertRaises(meraki.exceptions.APIError):
                fetch(statuses)

    def test_partial_client_lists_are_marked_and_not_cached(self):
        with patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "ENABLE_FILE_CACHING": "false"}, clear=True
        ), fake_runtime_modules():
            dynamic = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_clients_partial")
            manual = load_script_module("meraki-mcp.py", "test_manual_clients_partial")
            api_error = sys.modules["meraki"].exceptions.APIError

            def stalls(networkId, perPage, **kwargs):
                yield {"id": "a"}
                if perPage == 25:
                    raise api_error("504")
                yield {"id": "z"}

            for module in (dynamic, manual):
                module.clients_dashboard.networks.getNetworkClients = stalls
            for response in (asyncio.run(dynamic.getNetworkClients("N_1")), manual.get_clients("N_1")):
                response = json.loads(response)
                self.assertEqual([{"id": "a"}, {"id": "z"}], response["clients"])
                self.assertIn("failed to return one of the pages", response["_note"])
            self.assertEqual({}, dynamic.cache.cache)

            dynamic.clients_dashboard.networks.getNetworkClients = lambda networkId, **kwargs: [{"id": "a"}]
            for _ in range(2):
                response = json.loads(asyncio.run(dynamic.getNetworkClients("N_1")))
                self.assertIn("may be incomplete", response["_note"])
            self.assertEqual(1, len(dynamic.cache.cache))

    def test_client_list_errors_are_passed_through(self):
        with patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "ENABLE_FILE_CACHING": "false"}, clear=True
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_clients_error")

            def fail(networkId, **kwargs):
                raise TimeoutError("timed out")

            module.clients_dashboard.networks.getNetworkClients = fail
            self.assertEqual({"error": "timed out", "type": "TimeoutError"},
                             json.loads(asyncio.run(module.getNetworkClients("N_1"))))

    def test_cached_response_slices_are_bounded(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"MERAKI_API_KEY": "dummy", "RESPONSE_CACHE_DIR": directory}, clear=True
        ), fake_runtime_modules():
            module = load_script_module("meraki-mcp-dynamic.py", "test_dynamic_slice")
            path = module.save_response_to_file(list(range(500)), "networks", "getX", {})
            for offset, limit, expected in [(0, -1, [0]), (-5, 2, [0, 1]), (0, 1000, list(range(100)))]:
                with self.subTest(offset=offset, limit=limit):
                    response = json.loads(asyncio.run(module.get_cached_response(path, offset, limit)))
                    self.assertEqual(expected, response["data"])


class ManualServerSdkCompatibilityTests(unittest.TestCase):
    def test_manual_tools_only_send_parameters_the_sdk_accepts(self):
        """The SDK silently drops unknown parameters, so a wrong name looks like success."""
        import ast
        import inspect
        import re

        try:
            import meraki
        except ImportError:
            self.skipTest("Meraki SDK is not installed")
        dashboard = meraki.DashboardAPI(api_key="dummy", suppress_logging=True)

        def accepted(method):
            names = set(inspect.signature(method).parameters)
            for block in re.findall(r"(?:body|query|array)_params = \[(.*?)\]", inspect.getsource(method), re.S):
                names |= set(re.findall(r"\"(\w+)\"", block))
            return names

        checked, unsupported = 0, []
        for tool in ast.parse((ROOT / "meraki-mcp.py").read_text()).body:
            if not isinstance(tool, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            nodes = list(ast.walk(tool))
            # Names collected in a kwargs dict, through a literal, an assignment or _build_kwargs()
            sent = {n.slice.value for n in nodes if isinstance(n, ast.Subscript)
                    and isinstance(n.slice, ast.Constant) and getattr(n.value, "id", "") == "kwargs"}
            for n in nodes:
                if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "kwargs" and isinstance(n.value, ast.Dict):
                    sent |= {k.value for k in n.value.keys if isinstance(k, ast.Constant)}
                if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_build_kwargs":
                    sent |= {k.arg for k in n.keywords}
            for n in nodes:
                match = isinstance(n, ast.Call) and re.fullmatch(r"dashboard\.(\w+)\.(\w+)", ast.unparse(n.func))
                if match:
                    names = {k.arg for k in n.keywords if k.arg}
                    if any(k.arg is None for k in n.keywords):
                        names |= sent
                    checked += len(names)
                    unknown = names - accepted(getattr(getattr(dashboard, match[1]), match[2]))
                    unsupported += [f"{tool.name}: {name}" for name in sorted(unknown)]
        self.assertGreater(checked, 40)
        self.assertEqual([], unsupported)

    def test_every_manual_tool_calls_a_method_the_installed_sdk_provides(self):
        import re

        try:
            import meraki
        except ImportError:
            self.skipTest("Meraki SDK is not installed")

        dashboard = meraki.DashboardAPI(api_key="dummy", suppress_logging=True)
        source = (ROOT / "meraki-mcp.py").read_text()
        calls = set(re.findall(r"dashboard\.(\w+)\.(\w+)", source))
        self.assertGreater(len(calls), 50)
        missing = sorted(
            f"{section}.{method}"
            for section, method in calls
            if not callable(getattr(getattr(dashboard, section, None), method, None))
        )
        self.assertEqual([], missing)

    def test_guarded_method_names_exist_in_the_installed_sdk(self):
        import re

        try:
            import meraki
        except ImportError:
            self.skipTest("Meraki SDK is not installed")

        dashboard = meraki.DashboardAPI(api_key="dummy", suppress_logging=True)
        sdk_methods = {
            method
            for section in dir(dashboard)
            if not section.startswith("_") and hasattr(getattr(dashboard, section), "_session")
            for method in dir(getattr(dashboard, section))
        }
        source = (ROOT / "meraki-mcp.py").read_text()
        guarded = set(re.findall(r'_guard_write\("(\w+)"', source))
        self.assertEqual([], sorted(guarded - sdk_methods))


class ManualServerFixedToolTests(unittest.TestCase):
    def _load(self, name, env=None):
        environ = {"MERAKI_API_KEY": "dummy", "READ_ONLY_MODE": "false"}
        environ.update(env or {})
        return patch.dict(os.environ, environ, clear=True)

    def test_device_status_and_uplink_filter_org_wide_results_by_serial(self):
        with self._load("a", {"MERAKI_ORG_ID": "111"}), fake_runtime_modules():
            module = load_script_module("meraki-mcp.py", "test_manual_device_status")
            rows = [{"serial": "Q2XX-OTHER", "status": "offline"}, {"serial": "Q2XX-1", "status": "online"}]
            seen = []

            def fake(organization_id, **kwargs):
                seen.append((organization_id, kwargs))
                return rows

            module.dashboard.organizations.getOrganizationDevicesStatuses = fake
            module.dashboard.organizations.getOrganizationUplinksStatuses = fake

            self.assertEqual(rows[1], json.loads(module.get_device_status("Q2XX-1")))
            self.assertEqual(rows[1], json.loads(module.get_device_uplink("Q2XX-1", org_id="222")))
            missing = json.loads(module.get_device_uplink("Q2XX-NONE"))

        self.assertEqual(("111", {"total_pages": "all", "serials": ["Q2XX-1"]}), seen[0])
        self.assertEqual("222", seen[1][0])
        self.assertEqual("Q2XX-NONE", missing["serial"])
        self.assertIn("error", missing)

    def test_device_status_looks_up_organization_when_not_configured(self):
        with self._load("b"), fake_runtime_modules():
            module = load_script_module("meraki-mcp.py", "test_manual_device_org_lookup")
            module.dashboard.devices.getDevice = lambda serial: {"serial": serial, "networkId": "N_1"}
            module.dashboard.networks.getNetwork = lambda network_id: {"id": network_id, "organizationId": "999"}
            seen = []
            module.dashboard.organizations.getOrganizationDevicesStatuses = (
                lambda organization_id, **kwargs: seen.append(organization_id) or [{"serial": "Q2XX-1"}]
            )
            self.assertEqual({"serial": "Q2XX-1"}, json.loads(module.get_device_status("Q2XX-1")))
        self.assertEqual(["999"], seen)

    def test_remaining_fixed_tools_call_current_sdk_methods(self):
        with self._load("c", {"MERAKI_ORG_ID": "111"}), fake_runtime_modules():
            module = load_script_module("meraki-mcp.py", "test_manual_fixed_tools")
            module.get_organization_status()
            module.get_switch_vlans("N_1")
            module.get_security_center("N_1")
            module.create_switch_vlan("N_1", 20, "Voice", subnet="10.0.20.0/24", appliance_ip="10.0.20.1")
            calls = module.dashboard.calls

        self.assertEqual(
            [
                ("organizations", "getOrganizationDevicesStatusesOverview"),
                ("appliance", "getNetworkApplianceVlans"),
                ("appliance", "getNetworkApplianceSecurityEvents"),
                ("appliance", "createNetworkApplianceVlan"),
            ],
            [(call["section"], call["method"]) for call in calls],
        )
        self.assertEqual({"timespan": 86400, "perPage": 100}, calls[2]["kwargs"])
        self.assertEqual(("N_1", "20", "Voice"), calls[3]["args"])
        self.assertEqual({"subnet": "10.0.20.0/24", "applianceIp": "10.0.20.1"}, calls[3]["kwargs"])

    def test_create_vlan_is_blocked_in_read_only_mode(self):
        with self._load("d", {"READ_ONLY_MODE": "true"}), fake_runtime_modules():
            module = load_script_module("meraki-mcp.py", "test_manual_vlan_read_only")
            response = json.loads(module.create_switch_vlan("N_1", 20, "Voice"))
            self.assertEqual("Write operation blocked - READ_ONLY_MODE is enabled", response["error"])
            self.assertEqual([], module.dashboard.calls)


    def test_content_filtering_reaches_the_api_and_never_sends_an_empty_update(self):
        try:
            import meraki
        except ImportError:
            self.skipTest("Meraki SDK is not installed")
        with self._load("a"), fake_runtime_modules():
            module = load_script_module("meraki-mcp.py", "test_manual_content_filtering")
        appliance = meraki.DashboardAPI(api_key="dummy", suppress_logging=True).appliance
        sent = []
        appliance._session.put = lambda metadata, resource, payload: sent.append(payload) or {}
        module.dashboard.appliance = appliance

        module.update_appliance_content_filtering(
            "N_1", allowed_url_patterns=[], blocked_url_patterns=["example.org"],
            blocked_url_categories=["meraki:contentFiltering/category/C1"], url_category_list_size="fullList")
        self.assertEqual([{
            "allowedUrlPatterns": [], "blockedUrlPatterns": ["example.org"],
            "blockedUrlCategories": ["meraki:contentFiltering/category/C1"], "urlCategoryListSize": "fullList",
        }], sent)
        self.assertIn("Nothing to update", module.update_appliance_content_filtering("N_1"))
        self.assertEqual(1, len(sent))

    def test_network_events_stop_at_the_time_window(self):
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        with self._load("a"), fake_runtime_modules():
            module = load_script_module("meraki-mcp.py", "test_manual_events")
            calls = []

            def fake(network_id, total_pages, perPage, endingBefore=None, productType=None):
                """One event per hour going back forever, two per page."""
                calls.append(endingBefore)
                end = datetime.fromisoformat(endingBefore) if endingBefore else now
                times = [end - timedelta(hours=h) for h in (1, 2)]
                return {"pageStartAt": times[-1].isoformat(), "pageEndAt": end.isoformat(),
                        "events": [{"occurredAt": t.isoformat().replace("+00:00", "Z")} for t in times]}

            module.dashboard.networks.getNetworkEvents = fake
            result = json.loads(module.get_network_events("N_1", timespan=int(3.5 * 3600)))
            self.assertEqual((3, False, 2), (len(result["events"]), result["truncated"], len(calls)))

            calls.clear()
            result = json.loads(module.get_network_events("N_1", timespan=86400, max_pages=3))
            self.assertEqual((6, True, 3), (len(result["events"]), result["truncated"], len(calls)))

    def test_manual_disruptive_tools_require_confirmation(self):
        with self._load("a"), fake_runtime_modules():
            module = load_script_module("meraki-mcp.py", "test_manual_disruptive")
            batch = [{"resource": "/networks/N_1", "operation": "destroy", "body": {}}]
            for tool, args in [(module.reboot_device, ("Q2",)), (module.cycle_switch_ports, ("Q2", ["1"])),
                               (module.create_action_batch, ("1", batch))]:
                with self.subTest(tool=tool.__name__):
                    module.dashboard.calls.clear()
                    self.assertTrue(json.loads(tool(*args))["confirmation_required"])
                    self.assertEqual([], module.dashboard.calls)
                    tool(*args, confirm_destructive_action=True)
                    self.assertEqual(1, len(module.dashboard.calls))


class ManualServerSafetyTests(unittest.TestCase):
    def test_manual_dashboard_receives_configured_base_url(self):
        with patch.dict(
            os.environ,
            {
                "MERAKI_API_KEY": "dummy",
                "MERAKI_BASE_URL": "https://api.meraki.cn/api/v1",
            },
            clear=True,
        ), fake_runtime_modules() as dashboard_cls:
            load_script_module("meraki-mcp.py", "test_manual_base_url")

        self.assertEqual("https://api.meraki.cn/api/v1", dashboard_cls.instances[0].kwargs["base_url"])
        self.assertEqual(config.DEFAULT_MERAKI_CALLER, dashboard_cls.instances[0].kwargs["caller"])

    def test_manual_dashboard_receives_caller_override(self):
        with patch.dict(
            os.environ,
            {"MERAKI_API_KEY": "dummy", "MERAKI_PYTHON_SDK_CALLER": "InventoryTool ExampleOrg"},
            clear=True,
        ), fake_runtime_modules() as dashboard_cls:
            load_script_module("meraki-mcp.py", "test_manual_caller")
            self.assertEqual("InventoryTool ExampleOrg", dashboard_cls.instances[0].kwargs["caller"])

    def test_manual_destructive_tool_requires_write_mode_and_confirmation(self):
        with patch.dict(os.environ, {"MERAKI_API_KEY": "dummy"}, clear=True), fake_runtime_modules():
            read_only_module = load_script_module("meraki-mcp.py", "test_manual_read_only")
            read_only_response = json.loads(read_only_module.delete_network("N_123"))

        with patch.dict(
            os.environ,
            {"MERAKI_API_KEY": "dummy", "READ_ONLY_MODE": "false"},
            clear=True,
        ), fake_runtime_modules():
            write_module = load_script_module("meraki-mcp.py", "test_manual_confirm")
            missing_confirmation = json.loads(write_module.delete_network("N_123"))
            confirmed = write_module.delete_network("N_123", confirm_destructive_action=True)

            self.assertEqual(
                "Destructive operation requires explicit confirmation",
                missing_confirmation["error"],
            )
            self.assertEqual("Network N_123 deleted", confirmed)
            self.assertEqual("deleteNetwork", write_module.dashboard.calls[-1]["method"])

        self.assertEqual("Write operation blocked - READ_ONLY_MODE is enabled", read_only_response["error"])


if __name__ == "__main__":
    unittest.main()
