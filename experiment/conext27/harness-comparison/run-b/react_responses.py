"""Launch the pinned NIKA CLI with Responses enabled for this model only."""

from agent.llm import model_factory

load_model = model_factory.load_model


def responses_model(llm_provider, model, **kwargs):
    client = load_model(llm_provider, model, **kwargs)
    if llm_provider == "openai" and model == "gpt-6.1-sol":
        client.use_responses_api = True
        client.reasoning_effort = None
        client.reasoning = {"effort": "high"}
    return client


model_factory.load_model = responses_model

if __name__ == "__main__":
    from nika.cli.main import main

    main()
