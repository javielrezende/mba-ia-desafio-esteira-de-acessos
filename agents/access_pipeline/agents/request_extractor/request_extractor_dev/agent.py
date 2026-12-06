from agents.access_pipeline.agents.request_extractor.agent import request_extractor_agent

root_agent = request_extractor_agent.clone(update={"mode": "chat"})
