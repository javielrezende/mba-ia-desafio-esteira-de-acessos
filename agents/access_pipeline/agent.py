from google.adk import Workflow
from google.adk.apps import App
from google.adk.workflow import START

from agents.access_pipeline.agents.request_extractor.agent import request_extractor_agent
from agents.access_pipeline.nodes import (
    await_hr_input_node,
    plan_admission_node,
    plan_termination_node,
    prepare_request_node,
    record_hr_answer_node,
    triage_request_node,
)
from agents.access_pipeline.plugins import ModelRetryPlugin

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
    ],
)

app = App(
    root_agent=root_agent,
    name="access_pipeline",
    plugins=[ModelRetryPlugin()],
)
