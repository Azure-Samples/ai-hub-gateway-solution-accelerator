"""Compile Logic App deployment contracts offline; no Azure credentials or calls."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "shared"))
from contracttools import compile_parameters as compile_bicep_parameters

ENVIRONMENT_PARAMETERS = {
    "USAGE_PROCESSING_APP_SERVICE_PLAN_NAME": "usageProcessingAppServicePlanName",
    "LOGIC_APP_ACCESS_RESTRICTIONS_ENABLED": "logicAppAccessRestrictionsEnabled",
    "LOGIC_APP_IP_SECURITY_RESTRICTIONS": "logicAppIpSecurityRestrictions",
    "LOGIC_APP_SCM_IP_SECURITY_RESTRICTIONS": "logicAppScmIpSecurityRestrictions",
}


def resources(template):
    entries = template["resources"]
    return list(entries.values()) if isinstance(entries, dict) else entries


def resource(template, resource_type, name=None):
    return next(entry for entry in resources(template)
                if entry["type"] == resource_type and (name is None or entry["name"] == name))


def compile_parameters(entry_point, overrides=None):
    environment = os.environ.copy()
    for name in ENVIRONMENT_PARAMETERS:
        environment.pop(name, None)
    environment.update(overrides or {})
    with patch.dict(os.environ, environment, clear=True), redirect_stdout(io.StringIO()):
        compiled = compile_bicep_parameters(ROOT / "bicep" / "infra" / f"{entry_point}.bicepparam")
    return json.loads(compiled["templateJson"]), json.loads(compiled["parametersJson"])["parameters"]


@unittest.skipUnless(shutil.which("az"), "Local Azure CLI/Bicep compiler required")
class LogicAppDeploymentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiled = {name: compile_parameters(name) for name in ("main", "resources")}
        cls.hub = cls.compiled["resources"][0]
        cls.logic_deployment = resource(cls.hub, "Microsoft.Resources/deployments", "usageLogicApp")
        cls.logic = cls.logic_deployment["properties"]["template"]
        cls.site = resource(cls.logic, "Microsoft.Web/sites")
        cls.web_config = resource(cls.logic, "Microsoft.Web/sites/config",
                                  "[format('{0}/{1}', parameters('logicAppName'), 'web')]")

    def test_custom_plan_name_retains_the_original_fallback_and_tag(self):
        plan = resource(self.logic, "Microsoft.Web/serverfarms")
        self.assertEqual(self.logic["parameters"]["appServicePlanName"]["defaultValue"], "")
        self.assertEqual(
            self.logic["variables"]["resolvedAppServicePlanName"],
            "[if(not(empty(parameters('appServicePlanName'))), parameters('appServicePlanName'), "
            "format('hosting-plan-{0}', parameters('logicAppName')))]",
        )
        self.assertEqual(plan["name"], "[variables('resolvedAppServicePlanName')]")
        self.assertIn("variables('resolvedAppServicePlanName')", plan["tags"])
        self.assertEqual(self.site["properties"]["serverFarmId"],
                         "[resourceId('Microsoft.Web/serverfarms', variables('resolvedAppServicePlanName'))]")

    def test_vnet_integration_has_one_owner_for_new_and_existing_networks(self):
        self.assertEqual(self.site["properties"]["virtualNetworkSubnetId"],
                         "[parameters('functionAppSubnetId')]")
        self.assertFalse(any(entry["type"] == "Microsoft.Web/sites/networkConfig"
                             for entry in resources(self.logic)))
        subnet = json.dumps(self.logic_deployment["properties"]["parameters"]["functionAppSubnetId"])
        self.assertIn("if(parameters('useExistingVnet'),", subnet)
        self.assertIn("reference('vnetExisting').outputs.functionAppSubnetId.value", subnet)
        self.assertIn("reference('vnet').outputs.functionAppSubnetId.value", subnet)

    def test_hardening_is_opt_in_and_shared_at_creation_and_web_configuration(self):
        self.assertIs(self.site["properties"]["httpsOnly"], True)
        self.assertIs(self.logic["parameters"]["logicAppAccessRestrictionsEnabled"]["defaultValue"], False)
        self.assertEqual(
            self.logic["variables"]["accessRestrictions"],
            "[if(parameters('logicAppAccessRestrictionsEnabled'), "
            "createObject('ipSecurityRestrictionsDefaultAction', 'Deny', "
            "'scmIpSecurityRestrictionsDefaultAction', 'Deny', "
            "'scmIpSecurityRestrictionsUseMain', false(), "
            "'ipSecurityRestrictions', parameters('logicAppIpSecurityRestrictions'), "
            "'scmIpSecurityRestrictions', parameters('logicAppScmIpSecurityRestrictions')), createObject())]",
        )
        self.assertEqual(self.site["properties"]["siteConfig"], "[variables('accessRestrictions')]")
        web_config = self.web_config["properties"]
        self.assertIn("variables('accessRestrictions')", web_config)
        self.assertNotIn("'ipSecurityRestrictionsDefaultAction'", web_config)
        self.assertNotIn("'scmIpSecurityRestrictionsDefaultAction'", web_config)
        self.assertEqual(self.logic["parameters"]["logicAppIpSecurityRestrictions"]["defaultValue"], [])
        self.assertEqual(self.logic["parameters"]["logicAppScmIpSecurityRestrictions"]["defaultValue"], [])

    def test_both_entry_points_forward_settings_without_changing_access_defaults(self):
        parameter_names = list(ENVIRONMENT_PARAMETERS.values())
        for entry_point, (template, parameters) in self.compiled.items():
            with self.subTest(entry_point=entry_point):
                self.assertEqual(parameters["usageProcessingAppServicePlanName"]["value"], "")
                self.assertIs(parameters["logicAppAccessRestrictionsEnabled"]["value"], False)
                self.assertEqual(parameters["logicAppIpSecurityRestrictions"]["value"], [])
                self.assertEqual(parameters["logicAppScmIpSecurityRestrictions"]["value"], [])
                self.assertIs(template["parameters"]["logicAppUsePrivateEndpoint"]["defaultValue"], False)
                self.assertIs(template["parameters"]["logicAppPublicNetworkAccess"]["defaultValue"], True)
                if entry_point == "main":
                    wrapper = resource(template, "Microsoft.Resources/deployments")
                    for name in parameter_names:
                        self.assertEqual(wrapper["properties"]["parameters"][name]["value"],
                                         f"[parameters('{name}')]")
                else:
                    for name in parameter_names:
                        module_name = "appServicePlanName" if name == parameter_names[0] else name
                        self.assertEqual(self.logic_deployment["properties"]["parameters"][module_name]["value"],
                                         f"[parameters('{name}')]")

    def test_environment_overrides_preserve_independent_website_and_scm_rules(self):
        website_rules = [{"name": "client", "ipAddress": "192.0.2.10/32",
                          "action": "Allow", "priority": 100}]
        scm_rules = [{"name": "publisher", "ipAddress": "198.51.100.10/32",
                     "action": "Allow", "priority": 100}]
        overrides = {
            "USAGE_PROCESSING_APP_SERVICE_PLAN_NAME": "asp-usage-fixture",
            "LOGIC_APP_ACCESS_RESTRICTIONS_ENABLED": "true",
            "LOGIC_APP_IP_SECURITY_RESTRICTIONS": json.dumps(website_rules),
            "LOGIC_APP_SCM_IP_SECURITY_RESTRICTIONS": json.dumps(scm_rules),
        }
        for entry_point in self.compiled:
            with self.subTest(entry_point=entry_point):
                _, parameters = compile_parameters(entry_point, overrides)
                self.assertEqual(parameters["usageProcessingAppServicePlanName"]["value"], "asp-usage-fixture")
                self.assertIs(parameters["logicAppAccessRestrictionsEnabled"]["value"], True)
                self.assertEqual(parameters["logicAppIpSecurityRestrictions"]["value"], website_rules)
                self.assertEqual(parameters["logicAppScmIpSecurityRestrictions"]["value"], scm_rules)


if __name__ == "__main__":
    unittest.main()
