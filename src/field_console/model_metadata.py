"""Model labels from a live agent definition, never a local model setting."""


def definition_model(value, expected_agent):
    versions = value.get("versions") if isinstance(value, dict) else None
    latest = versions.get("latest") if isinstance(versions, dict) else None
    latest = latest if isinstance(latest, dict) else {}
    result = {"model": None, "source": "not_reported", "reason": "Agent definition did not report a model.",
              "agent_version": latest.get("version")}
    if not isinstance(latest, dict) or latest.get("name") != expected_agent or latest.get("draft") is True:
        return result
    definition = latest.get("definition", {})
    if not isinstance(definition, dict):
        return result
    model = definition.get("model")
    field = "model"
    if not isinstance(model, str) and definition.get("kind") == "hosted":
        variables = definition.get("environment_variables")
        model = variables.get("AZURE_AI_MODEL_DEPLOYMENT_NAME") if isinstance(variables, dict) else None
        field = "environment_variables.AZURE_AI_MODEL_DEPLOYMENT_NAME"
    if (isinstance(model, str) and model.strip() and len(model) <= 256
            and not any(ord(char) < 32 for char in model) and not model.startswith(("http:", "https:"))):
        result.update(model=model, source=f"foundry.agent.version.{latest.get('version')}.definition.{field}", reason=None)
    return result
