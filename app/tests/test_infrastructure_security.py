"""Security invariants for the infrastructure template."""

import re
from pathlib import Path


INFRASTRUCTURE = Path(__file__).parents[2] / "infrastructure" / "main.bicep"
KEY_VAULT_PIN = re.compile(r"'Microsoft\.KeyVault/[\w/]+@([^']+)'")


def test_key_vault_control_plane_api_survives_the_2027_retirement():
    # Key Vault control-plane API versions before 2026-02-01 stop working on 2027-02-27.
    pins = [
        (bicep.name, version)
        for bicep in sorted(INFRASTRUCTURE.parent.rglob("*.bicep"))
        for version in KEY_VAULT_PIN.findall(bicep.read_text(encoding="utf-8"))
    ]

    assert len(pins) >= 2, "The vault and its allowlist secret must both be declared."
    retiring = [(name, v) for name, v in pins if v < "2026-02-01" or "preview" in v.lower()]
    assert not retiring, f"Retiring or preview Key Vault API versions: {retiring}"


def test_recipient_allowlist_is_securely_provided_from_key_vault():
    template = INFRASTRUCTURE.read_text(encoding="utf-8")

    assert "@secure()\nparam allowedRecipients string" in template
    assert "resource allowedRecipientsSecret 'Microsoft.KeyVault/vaults/secrets@" in template
    assert "value: allowedRecipients" in template
    assert (
        "value: '@Microsoft.KeyVault(VaultName=${keyVault.name};"
        "SecretName=${allowedRecipientsSecret.name})'"
    ) in template


def test_function_uses_managed_identity_with_least_privilege_for_key_vault():
    template = INFRASTRUCTURE.read_text(encoding="utf-8")

    assert "enableRbacAuthorization: true" in template
    assert "keyVaultReferenceIdentity: uami.id" in template
    assert "keyVaultSecretsUserRoleId = subscriptionResourceId(" in template
    assert "'4633458b-17de-408a-b874-0445c86b69e6'" in template
    assert "name: guid(keyVault.id, uami.id, keyVaultSecretsUserRoleId)" in template
    assert "roleDefinitionId: keyVaultSecretsUserRoleId" in template
