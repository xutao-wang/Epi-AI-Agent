from __future__ import annotations

from dataclasses import asdict
import json

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from pydantic import ValidationError

from api.schemas import ResumeInterruptRequest
from epi_agent.artifacts import DatasetPlan
from epi_agent.db_rag.reviews import RequestDatasetPlanReviewTool
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import ToolExecutionError
from epi_agent.runtime import analysis_completion_issues
from epi_agent.tool_packs.general.clarification import RequestClarificationTool
from utils.review_interrupts import InvalidInterruptDecisionError, validate_resume_decision
from test_review_output_selection import runtime


def review_graph(runtime, draft=None):
    context, _, _, fields = runtime
    if draft is None:
        plan = DatasetPlan(study_id='study', goal='Select age and sex', concepts=[{'concept_id': field['column'], 'label': field['column'], 'fields': [field]} for field in fields[1:]], required_fields=[fields[0]])
        draft = context.artifact_store.save_dataset_plan(plan)

    def review(state):
        result = RequestDatasetPlanReviewTool().invoke({'plan_id': draft.id, 'version': draft.version}, context)
        return {
            'message': result.message,
            'decision': result.conversation_review_decision,
            'artifact': result.artifacts[0],
        }

    builder = StateGraph(dict)
    builder.add_node('review', review)
    builder.add_edge(START, 'review')
    builder.add_edge('review', END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config = {'configurable': {'thread_id': 'feedback'}}
    assert graph.invoke({}, config)['__interrupt__']
    return graph, config, context, draft


def completion_issues(context, *references):
    return analysis_completion_issues({
        'artifacts': context.artifact_store.snapshot(),
        'current_turn_artifact_refs': [asdict(ref) for ref in references],
    })


def interrupt():
    return {'type': 'dataset_plan_review', 'view': {'concept_groups': [{'concept_id': 'age'}, {'concept_id': 'sex'}]}}


def test_scope_is_accepted_only_for_revision_and_normalized_against_concepts():
    request = ResumeInterruptRequest(action='revise', feedback="don't choose this", review_concept_id=' sex ', selected_column_keys=['source::participants::age'])
    payload = request.model_dump(exclude_none=True)
    assert payload['review_concept_id'] == 'sex'
    assert validate_resume_decision(interrupt(), payload) == payload
    with pytest.raises(ValidationError):
        ResumeInterruptRequest(action='approve', review_concept_id='sex')
    with pytest.raises(InvalidInterruptDecisionError):
        validate_resume_decision(interrupt(), {**payload, 'review_concept_id': 'missing'})
    with pytest.raises(InvalidInterruptDecisionError):
        validate_resume_decision({'type': 'dataset_review'}, payload)


@pytest.mark.parametrize('scope', ['sex', None])
def test_revision_exposes_selection_difference_and_optional_scope(runtime, scope):
    graph, config, context, _ = review_graph(runtime)
    payload = {'action': 'revise', 'feedback': "don't choose this", 'selected_column_keys': ['source::participants::age']}
    if scope:
        payload['review_concept_id'] = scope
    result = graph.invoke(Command(resume=payload), config)
    revised = max(context.artifact_store.list_artifacts(kind='dataset_plan'), key=lambda item: item.version)
    feedback = revised.provenance['review_context']
    assert feedback['concept_id'] == scope
    assert feedback['selected_column_keys'] == ['source::participants::age']
    assert feedback['excluded_column_keys'] == ['source::participants::sex']
    assert json.dumps(feedback, sort_keys=True) in result['message']
    assert result['decision']['text'] == "don't choose this"


def test_direct_tool_rejects_unknown_scope_before_saving_revision(runtime):
    graph, config, context, _ = review_graph(runtime)
    before = len(context.artifact_store.list_artifacts(kind='dataset_plan'))
    with pytest.raises(ToolExecutionError) as error:
        graph.invoke(Command(resume={'action': 'revise', 'feedback': "don't choose this", 'review_concept_id': 'missing'}), config)
    assert error.value.code == 'REVIEW_DECISION_INVALID'
    assert len(context.artifact_store.list_artifacts(kind='dataset_plan')) == before


def test_repeated_concept_ids_keep_their_fields_and_revision_scope(runtime):
    context, _, _, fields = runtime
    plan = DatasetPlan(
        study_id="study", goal="Compare demographics", required_fields=[fields[0]],
        concepts=[dict(concept_id="covariate", label=field["column"], fields=[field])
                  for field in fields[1:]],
    )
    draft = context.artifact_store.save_dataset_plan(plan)
    graph, config, _, _ = review_graph(runtime, draft)
    event = graph.get_state(config).interrupts[0].value
    groups = event["view"]["concept_groups"]
    assert [(g["concept_label"], [f["column"] for f in g["columns"]]) for g in groups] == [
        ("age", ["age"]), ("sex", ["sex"]),
    ]
    assert len({g["concept_id"] for g in groups}) == 2
    decision = validate_resume_decision(event, dict(
        action="revise", review_concept_id=groups[1]["concept_id"], feedback="Explain this field.",
    ))
    result = graph.invoke(Command(resume=decision), config)
    edited = context.artifact_store.require(result["artifact"])
    assert edited.provenance["review_context"]["concept_label"] == "sex"
    assert edited.provenance["review_context"]["concept_id"] == groups[1]["concept_id"]
    assert edited.content["concepts"] == plan.model_dump(mode="json")["concepts"]


def test_empty_approval_is_rejected_before_interrupt_resume(runtime):
    graph, config, _, _ = review_graph(runtime)
    before = graph.get_state(config).interrupts
    with pytest.raises(InvalidInterruptDecisionError, match='Select at least one variable'):
        validate_resume_decision(interrupt(), {'action': 'approve', 'selected_column_keys': []})
    assert graph.get_state(config).interrupts == before


def test_direct_tool_rejects_empty_approval_without_artifact_creation(runtime):
    graph, config, context, _ = review_graph(runtime)
    before = len(context.artifact_store.list_artifacts(kind='dataset_plan'))
    with pytest.raises(ToolExecutionError) as error:
        graph.invoke(Command(resume={'action': 'approve', 'selected_column_keys': []}), config)
    assert error.value.code == 'REVIEW_SELECTION_REQUIRED'
    assert len(context.artifact_store.list_artifacts(kind='dataset_plan')) == before
    assert not context.artifact_store.snapshot().get('datasets')


def test_empty_revision_delivers_feedback_and_keeps_reference_only_draft(runtime):
    graph, config, context, original = review_graph(runtime)
    prior_content = context.artifact_store.require(original).content
    result = graph.invoke(Command(resume={'action': 'revise', 'selected_column_keys': [], 'feedback': 'Use marital status instead.'}), config)
    revised = max(context.artifact_store.list_artifacts(kind='dataset_plan'), key=lambda item: item.version)
    assert revised.status == 'draft'
    assert revised.content == prior_content
    review_context = revised.provenance['review_context']
    assert review_context['selection_empty'] is True
    assert review_context['selected_column_keys'] == []
    assert review_context['excluded_column_keys'] == ['source::participants::age', 'source::participants::sex']
    assert result['decision']['text'] == 'Use marital status instead.'
    assert 'reference only' in result['message']
    assert not context.artifact_store.snapshot().get('datasets')
    with pytest.raises(ToolExecutionError) as error:
        RequestDatasetPlanReviewTool().invoke({'plan_id': revised.id, 'version': revised.version}, context)
    assert error.value.code == 'PLAN_REVISION_REQUIRED'


@pytest.mark.parametrize('selected_keys', [[], ['source::participants::age']])
def test_switching_studies_can_pause_with_a_reference_plan(runtime, selected_keys):
    graph, config, context, original = review_graph(runtime)
    result = graph.invoke(Command(resume={
        'action': 'revise',
        'feedback': 'I wanted you to use TB study',
        'selected_column_keys': selected_keys,
    }), config)
    revised = result['artifact']

    assert analysis_completion_issues({
        "artifacts": context.artifact_store.snapshot(),
        "current_turn_artifact_refs": [asdict(original)],
        "current_turn_output_artifact_refs": [asdict(revised)],
    }) == []
    assert completion_issues(context, original, revised) == []
    assert context.artifact_store.require(revised).status == 'draft'
    assert result['decision']['text'] == 'I wanted you to use TB study'


def test_checked_revision_can_be_reviewed_again_when_user_keeps_it(runtime):
    graph, config, _, _ = review_graph(runtime)
    result = graph.invoke(Command(resume={
        'action': 'revise',
        'feedback': 'Keep the selected fields for this study',
        'selected_column_keys': ['source::participants::age'],
    }), config)
    revised = result['artifact']

    review, review_config, _, _ = review_graph(runtime, revised)
    visible = review.get_state(review_config).interrupts[0].value
    assert visible['type'] == 'dataset_plan_review'
    assert visible['artifact']['id'] == revised.id
    assert visible['view']['selected_fields'] == ['source::participants::age']


def test_checked_revision_message_explains_replacement_and_clarification(runtime):
    graph, config, _, _ = review_graph(runtime)
    result = graph.invoke(Command(resume={
        'action': 'revise',
        'feedback': 'I wanted you to use TB study',
        'selected_column_keys': ['source::participants::age'],
    }), config)

    assert 'available and unavailable' in result['message']
    assert 'general-request_clarification' in result['message']
    assert 'wait for the user' in result['message']


def test_reference_revision_provenance_works_without_review_context(runtime):
    _, _, context, original = review_graph(runtime)
    plan = DatasetPlan.model_validate(context.artifact_store.require(original).content)
    legacy = context.artifact_store.save_dataset_plan(plan, provenance={
        'producer': 'dbrag-request_dataset_plan_review',
        'review_action': 'revise',
        'review_feedback': 'I wanted you to use TB study',
    })

    assert completion_issues(context, legacy) == []
    review_graph(runtime, legacy)


@pytest.mark.parametrize('provenance', [
    {},
    {'producer': 'dbrag-save_dataset_plan', 'review_action': 'revise'},
    {'producer': 'dbrag-request_dataset_plan_review', 'review_action': 'approve_selected_plan'},
])
def test_other_drafts_still_require_review(runtime, provenance):
    _, _, context, original = review_graph(runtime)
    plan = DatasetPlan.model_validate(context.artifact_store.require(original).content)
    draft = context.artifact_store.save_dataset_plan(plan, provenance=provenance)

    assert completion_issues(context, draft) == [
        f'dataset_plan_review_required:{draft.id}:v{draft.version}',
    ]
    review_graph(runtime, draft)


def test_saved_replacement_still_requires_exact_approval_before_extraction(runtime):
    graph, config, context, original = review_graph(runtime)
    revised = graph.invoke(Command(resume={
        'action': 'revise',
        'feedback': 'Use age only',
        'selected_column_keys': ['source::participants::age'],
    }), config)['artifact']
    registry = build_db_rag_tool_registry()
    replacement_content = context.artifact_store.require(revised).content
    replacement, = registry.invoke('dbrag-save_dataset_plan', {
        'plan': replacement_content,
        'prior_id': revised.id,
        'prior_version': revised.version,
    }, context=context).artifacts

    assert context.artifact_store.require(revised).status == 'superseded'
    assert completion_issues(context, original, revised, replacement) == [
        f'dataset_plan_review_required:{replacement.id}:v{replacement.version}',
    ]
    sql = 'SELECT id, age FROM participants'
    for reference in (revised, replacement):
        with pytest.raises(ToolExecutionError) as error:
            registry.invoke('dbrag-validate_and_extract', {
                'plan_id': reference.id, 'plan_version': reference.version, 'sql': sql,
            }, context=context)
        assert error.value.code == 'PLAN_VERSION_NOT_APPROVED'
    assert not context.artifact_store.snapshot().get('datasets')

    graph, config, _, _ = review_graph(runtime, replacement)
    approved = graph.invoke(Command(resume={
        'action': 'approve',
        'selected_column_keys': ['source::participants::age'],
    }), config)['artifact']
    assert completion_issues(context, replacement, approved) == [
        f'dataset_extraction_required:{approved.id}:v{approved.version}',
    ]
    with pytest.raises(ToolExecutionError) as error:
        registry.invoke('dbrag-save_dataset_plan', {
            'plan': replacement_content,
            'prior_id': approved.id,
            'prior_version': approved.version,
        }, context=context)
    assert error.value.code == 'PLAN_REVISION_NOT_AUTHORIZED'
    assert context.artifact_store.require(approved).status == 'approved'
    extracted = registry.invoke('dbrag-validate_and_extract', {
        'plan_id': approved.id, 'plan_version': approved.version, 'sql': sql,
    }, context=context)
    assert context.artifact_store.require(extracted.artifacts[0]).status == 'pending_review'


@pytest.mark.parametrize('selected_keys', [
    ['source::participants::age', 'source::participants::sex'],
    [],
])
def test_explicit_return_can_save_and_review_the_previous_plan(runtime, selected_keys):
    graph, config, context, original = review_graph(runtime)
    original_content = context.artifact_store.require(original).content
    revised = graph.invoke(Command(resume={
        'action': 'revise',
        'feedback': 'Return to the previous plan with both age and sex',
        'selected_column_keys': selected_keys,
    }), config)['artifact']
    registry = build_db_rag_tool_registry()
    restored, = registry.invoke('dbrag-save_dataset_plan', {
        'plan': original_content,
        'prior_id': revised.id,
        'prior_version': revised.version,
    }, context=context).artifacts
    assert restored.version == revised.version + 1
    assert context.artifact_store.require(restored).content == original_content
    assert analysis_completion_issues({
        "artifacts": context.artifact_store.snapshot(),
        "current_turn_artifact_refs": [asdict(original), asdict(revised)],
        "current_turn_output_artifact_refs": [asdict(revised), asdict(restored)],
    }) == [f"dataset_plan_review_required:{restored.id}:v{restored.version}"]
    review, review_config, _, _ = review_graph(runtime, restored)
    assert review.get_state(review_config).interrupts[0].value['artifact']['id'] == restored.id
    assert not context.artifact_store.snapshot().get('datasets')


def test_unavailable_revision_pauses_with_visible_options_and_no_dataset(runtime):
    graph, config, context, original = review_graph(runtime)
    revised = graph.invoke(Command(resume={
        'action': 'revise',
        'feedback': 'Include marital status',
        'selected_column_keys': ['source::participants::age', 'source::participants::sex'],
    }), config)['artifact']
    before = context.artifact_store.snapshot()
    clarification = {
        'question': 'Continue with age and sex, or provide data with marital status?',
        'reason': 'Study has age and sex. Marital status is unavailable.',
        'options': [
            {'id': 'continue', 'label': 'Continue with age and sex'},
            {'id': 'provide_data', 'label': 'Provide data with marital status'},
        ],
    }

    def clarify(_state):
        assert completion_issues(context, original, revised) == []
        result = RequestClarificationTool().invoke(clarification, context)
        return {'exchange': result.clarification_exchange, 'message': result.message}

    builder = StateGraph(dict)
    builder.add_node('clarify', clarify)
    builder.add_edge(START, 'clarify')
    builder.add_edge('clarify', END)
    waiting = builder.compile(checkpointer=InMemorySaver())
    config = {'configurable': {'thread_id': 'unavailable-revision'}}
    paused = waiting.invoke({}, config)
    pending, = paused['__interrupt__']
    assert pending.value == {'type': 'agent_clarification', **clarification}
    assert 'exchange' not in paused
    assert context.artifact_store.snapshot() == before
    assert not before.get('datasets')

    answered = waiting.invoke(Command(resume={
        'action': 'answer',
        'answer': 'Continue with age and sex',
        '_clarification_interrupt_id': pending.id,
    }), config)
    assert answered['exchange']['answer'] == 'Continue with age and sex'
    instruction = answered['message']
    assert 'prior_id' in instruction and 'prior_version' in instruction
    assert 'filters' in instruction and 'joins' in instruction
    assert 'selected outputs' in instruction
    assert 'clarified analysis' in instruction
