from google.adk import Workflow
from google.adk.apps import App
from google.adk.workflow import START, JoinNode

from agents.access_pipeline.agents.request_extractor.agent import request_extractor_agent
from agents.access_pipeline.nodes import (
    approval_gate_node,
    await_hr_input_node,
    await_manager_approval_node,
    fail_request_node,
    finish_request_node,
    plan_admission_node,
    plan_termination_node,
    prepare_request_node,
    provision_chat_node,
    provision_cloud_node,
    provision_email_node,
    provision_github_node,
    provision_sensitive_node,
    record_hr_answer_node,
    revoke_chat_node,
    revoke_cloud_node,
    revoke_email_node,
    revoke_github_node,
    triage_request_node,
)
from agents.access_pipeline.plugins import AuditPlugin, ModelRetryPlugin

# Fan-in: each join waits for ALL its predecessors and hands {node: output} on.
admission_join = JoinNode(name="admission_join")
termination_join = JoinNode(name="termination_join")

root_agent = Workflow(
    name="access_pipeline",
    description="Turns an HR request into exactly the accesses of the policy, asking HR when data is missing.",
    edges=[
        (START, prepare_request_node, request_extractor_agent),
        (request_extractor_agent, triage_request_node, {
            "ask_hr": await_hr_input_node,
            "admission": plan_admission_node,
            "termination": plan_termination_node,
        }),
        # Loop: HR's answer goes back to the extractor with the original text.
        (await_hr_input_node, record_hr_answer_node, request_extractor_agent),

        # Admission: four systems in parallel + the approval branch (fan-out).
        (plan_admission_node, {
            "provision": (
                provision_email_node,
                provision_github_node,
                provision_chat_node,
                provision_cloud_node,
                approval_gate_node,
            ),
            "invalid": fail_request_node,
        }),
        # Only the approval branch pauses; it always ends in provision_sensitive_node.
        (approval_gate_node, {"await": await_manager_approval_node, "skip": provision_sensitive_node}),
        (await_manager_approval_node, provision_sensitive_node),
        (
            (provision_email_node, provision_github_node, provision_chat_node, provision_cloud_node,
             provision_sensitive_node),
            admission_join,
            finish_request_node,
        ),

        # Termination: four systems in parallel (fan-out) and the join.
        (plan_termination_node, (revoke_email_node, revoke_github_node, revoke_chat_node, revoke_cloud_node)),
        ((revoke_email_node, revoke_github_node, revoke_chat_node, revoke_cloud_node), termination_join,
         finish_request_node),
    ],
)

app = App(
    root_agent=root_agent,
    name="access_pipeline",
    plugins=[ModelRetryPlugin(), AuditPlugin()],
)
