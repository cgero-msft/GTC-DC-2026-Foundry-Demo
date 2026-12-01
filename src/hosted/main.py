"""Responses protocol entrypoint; importing it does not construct an agent."""

from __future__ import annotations


def prepare_options(request, options):
    from field_agent.bounds import bounded_options

    return bounded_options(options)


def configure_private_observability(
    *, connection_string=None, log_level=None, enable_sensitive_data=False,
):
    from azure.ai.agentserver.core import configure_observability

    configure_observability(
        connection_string=connection_string,
        log_level=log_level,
        enable_sensitive_data=False,
    )


def main() -> None:
    from agent_framework_foundry_hosting import ResponsesHostServer

    from field_agent.agent import build_agent

    ResponsesHostServer(
        agent=build_agent,
        history_source="agent_server",
        prepare_options=prepare_options,
        configure_observability=configure_private_observability,
    ).run()


if __name__ == "__main__":
    main()
