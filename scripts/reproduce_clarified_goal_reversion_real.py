#!/usr/bin/env python3.12
"""Exercise the recorded HbA1c goal change through approved analysis with real services."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import sys

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.review_continuation_smoke import main
from scripts.smoke_nhanes_mcp_extraction_real import MODEL, checkpoint_store, record
from scripts.smoke_nhanes_mcp_only_real import PROMPT_LABEL, identity
from scripts.smoke_nhanes_python_extraction_real import prepare_environment

QUESTION = (
    'Among adults aged 20 or older, how does average measured HbA1c differ between those with '
    'and without self-reported diagnosed diabetes? Include borderline responses in the group '
    'without diagnosed diabetes. Report the survey-weighted mean and 95% confidence interval '
    'for each group, and the diagnosed-minus-not-diagnosed difference in HbA1c percentage '
    'points with its confidence interval.'
)
FEEDBACK = 'I only wanted A1C, not age or diabetes status'
ANSWER = (
    'Extract HbA1c and survey-design variables only, for an overall adult mean rather than '
    'a diabetes-group comparison.'
)


def output_columns(plan):
    return {field['column'] for concept in plan['concepts'] for field in concept['fields']}


def uses_diabetes(plan):
    # An unused left join / inspected codebook does not establish diabetes grouping.
    # Examine selected group fields and cohort constraints instead.
    inputs = {key: plan.get(key) for key in ('concepts', 'required_fields', 'filters', 'reductions')}
    return bool(re.search(r'DIQ010', json.dumps(inputs), re.I))


def verify_overall_cohort(dataset, plan, out, conversation):
    """Compare measured-adult records with original XPT bytes, independently of MCP."""
    import pandas as pd
    from utils.dataset_artifacts import load_dataset_artifact
    from utils.user_storage import UserStorageLayout

    storage = UserStorageLayout(out / 'runtime').thread(conversation.owner, conversation.thread)
    observed, _ = load_dataset_artifact(dataset.content, runtime_root=storage)
    fields = plan['required_fields'] + [f for c in plan['concepts'] for f in c['fields']]
    aliases = {f.get('output_column') or f['column']: f['column'] for f in fields}
    expected_columns = ['SEQN', 'LBXGH', 'WTMEC2YR', 'SDMVSTRA', 'SDMVPSU']
    assert set(aliases.values()) == set(expected_columns), aliases
    observed = observed.rename(columns=aliases).loc[:, expected_columns].dropna(subset=['LBXGH'])
    cache = out / 'cache/2017-2018'
    demo = pd.read_sas(cache / 'DEMO_J.xpt', format='xport')
    ghb = pd.read_sas(cache / 'GHB_J.xpt', format='xport')
    expected = demo.loc[demo.RIDAGEYR.ge(20), [c for c in expected_columns if c != 'LBXGH']].merge(
        ghb[['SEQN', 'LBXGH']], on='SEQN', how='inner', validate='one_to_one',
    ).dropna(subset=['LBXGH']).loc[:, expected_columns]
    pd.testing.assert_frame_equal(
        observed.sort_values('SEQN').reset_index(drop=True),
        expected.sort_values('SEQN').reset_index(drop=True), check_dtype=False, check_exact=True,
    )
    valid = expected.loc[expected.WTMEC2YR.gt(0)]
    mean = float((valid.LBXGH * valid.WTMEC2YR).sum() / valid.WTMEC2YR.sum())
    record(out / 'independent-cohort-check.json', {'measured_adults': len(expected), 'weighted_mean': mean})
    return mean


def exercise(page, conversation, out, stage):
    from playwright.sync_api import expect

    actions = []
    record(out / 'historical-actions.json', {'question': QUESTION, 'dataset_feedback': FEEDBACK, 'clarification_answer': ANSWER})

    def timeout():
        return min(8000, conversation.remaining_ms())

    def capture(label, state):
        record(out / f'{label}-state.json', state)
        store = checkpoint_store(conversation.checkpoint, conversation.thread, out / f'{label}-checkpoint.json')
        page.screenshot(path=str(out / f'{label}.png'), timeout=timeout())
        return store

    def action(value):
        actions.append(value)
        record(out / 'actions.json', actions)

    def next_event(after, label):
        def ready():
            state = conversation.state()
            event = state.get('active_interrupt')
            if event and event['id'] != after:
                record(out / f'{label}-state.json', state)
                return state
            conversation.check_run(state)
            if state['run']['state'] == 'done' and event is None:
                record(out / f'{label}-state.json', state)
                return state
            return None
        return conversation.wait_until(ready, label)

    def answer_clarification(state, *, cycle=False):
        event = state['active_interrupt']
        assert event['type'] == 'agent_clarification'
        panel = page.get_by_role('region', name='Clarification needed', exact=True)
        if cycle:
            assert re.search(r'cycle|release|year', event['question'] + ' ' + event.get('reason', ''), re.I), event
            matching = [option for option in event['options'] if re.search(r'2017\s*[-–—]\s*2018', option['label'])]
            answer = matching[0]['label'] if matching else 'Use NHANES 2017–2018.'
        else:
            matching = [option for option in event['options'] if 'overall' in option['label'].lower() and 'mean' in option['label'].lower()]
            answer = matching[0]['label'] if matching else ANSWER
        if matching:
            panel.get_by_role('radio', name=answer, exact=True).check(timeout=timeout())
        else:
            panel.get_by_role('radio', name='Provide feedback', exact=True).check(timeout=timeout())
            panel.get_by_label('Feedback', exact=True).fill(answer, timeout=timeout())
        action({'type': 'clarification', 'interrupt_id': event['id'], 'question': event['question'], 'answer': answer})
        panel.get_by_role('button', name='Continue', exact=True).click(timeout=timeout())
        return event['id']

    def approve_plan(state, label, *, initial=False):
        event = state['active_interrupt']
        assert event['type'] == 'dataset_plan_review', event
        store = capture(label, state)
        draft = store.require(event['artifact']['id'])
        plan = draft.content
        assert plan['study_id'] == 'nhanes-2017-2018', plan['study_id']
        assert plan['source_codebooks'], 'The production MCP route is required'
        panel = page.get_by_role('region', name='Review dataset plan', exact=True)
        panel.get_by_role('button', name='All concepts', exact=True).click(timeout=timeout())
        excluded = []
        for group in event['view']['concept_groups'] if initial else []:
            for column in group['columns']:
                if column['column'] in {'DIQ010', 'RIDAGEYR'}:
                    checkbox = panel.get_by_role('checkbox', name=f"{column['table']} · {column['column']}", exact=True)
                    checkbox.uncheck(timeout=timeout())
                    expect(checkbox).not_to_be_checked(timeout=timeout())
                    excluded.append(column['key'])
        if initial:
            assert any('DIQ010' in key for key in excluded), 'Initial review did not expose diabetes status'
        else:
            record(out / f'{label}-goal.json', {'goal': plan['goal'], 'uses_diabetes': uses_diabetes(plan)})
            assert not uses_diabetes(plan), 'After the overall-mean choice, the proposed plan reintroduced diabetes input/cohort references'
            assert not {'DIQ010', 'RIDAGEYR'} & output_columns(plan), 'The revised plan restored unchecked outputs'
        action({'type': 'approve_plan', 'interrupt_id': event['id'], 'artifact': identity(event['artifact']), 'goal': plan['goal'], 'excluded_keys': excluded})
        panel.get_by_role('button', name='Approve plan and extract', exact=True).click(timeout=timeout())
        return event['id']

    page.get_by_label('Model', exact=True).select_option(MODEL, timeout=timeout())
    page.get_by_label(PROMPT_LABEL).fill(QUESTION, timeout=timeout())
    page.get_by_role('button', name='Send', exact=True).click(timeout=timeout())
    conversation.wait_for_thread()
    state = next_event(None, 'initial-interrupt')
    if (state.get('active_interrupt') or {}).get('type') == 'agent_clarification':
        after = answer_clarification(state, cycle=True)
        state = next_event(after, 'initial-plan')
    after = approve_plan(state, 'initial-plan', initial=True)
    stage('initial_plan_approved_with_diabetes_and_age_excluded')
    state = next_event(after, 'after-initial-plan')
    event = state.get('active_interrupt')
    assert event, 'The agent completed before producing the requested data or scientific clarification'
    if event['type'] == 'dataset_review':
        store = capture('initial-dataset', state)
        dataset = store.require(event['artifact']['id'])
        assert not {'DIQ010', 'RIDAGEYR'} & output_columns(store.require(dataset.content['provenance']['plan_id']).content)
        stage('initial_dataset_review_reached', initial_rows=dataset.content['row_count'])
        panel = page.get_by_role('region', name='Review extracted dataset', exact=True)
        panel.get_by_label('Feedback for the next dataset attempt', exact=True).fill(FEEDBACK, timeout=timeout())
        action({'type': 'dataset_revision', 'interrupt_id': event['id'], 'feedback': FEEDBACK})
        panel.get_by_role('button', name='Request revision', exact=True).click(timeout=timeout())
        after = event['id']
        state = next_event(after, 'after-dataset-feedback')
    else:
        stage('clarified_before_initial_extraction', interrupt_type=event['type'])

    event = state.get('active_interrupt')
    assert event, 'The agent ended before resolving the changed analysis goal'
    if event['type'] == 'dataset_review':
        # The current app may reuse/retry the already restricted extract. Make
        # the same overall-mean choice explicit through its available control;
        # do not force a clarification dialog or a new preparation plan.
        capture('reopened-dataset', state)
        panel = page.get_by_role('region', name='Review extracted dataset', exact=True)
        panel.get_by_label('Feedback for the next dataset attempt', exact=True).fill(ANSWER, timeout=timeout())
        action({'type': 'explicit_overall_goal_feedback', 'interrupt_id': event['id'], 'feedback': ANSWER})
        panel.get_by_role('button', name='Request revision', exact=True).click(timeout=timeout())
        stage('overall_mean_explicitly_chosen_through_dataset_feedback')
        state = next_event(event['id'], 'after-explicit-overall-choice')
        event = state.get('active_interrupt')
    if event and event['type'] == 'agent_clarification':
        capture('overall-clarification', state)
        after = answer_clarification(state)
        stage('overall_mean_explicitly_chosen')
        state = next_event(after, 'overall-plan-or-dataset')
        event = state.get('active_interrupt')
    if event and event['type'] == 'dataset_plan_review':
        after = approve_plan(state, 'overall-plan')
        stage('overall_mean_plan_approved')
        state = next_event(after, 'overall-dataset')
        event = state.get('active_interrupt')
    assert event and event['type'] == 'dataset_review', 'The agent did not reach an overall-HbA1c dataset review'
    store = capture('overall-dataset', state)
    corrected = store.require(event['artifact']['id'])
    plan_id = corrected.content['provenance']['plan_id']
    corrected_plan = store.require(plan_id)
    assert not uses_diabetes(corrected_plan.content)
    assert not {'DIQ010', 'RIDAGEYR'} & output_columns(corrected_plan.content)
    reference_mean = verify_overall_cohort(corrected, corrected_plan.content, out, conversation)
    prior_plan_ids = {p.id for p in store.list_artifacts(kind='dataset_plan')}
    record(out / 'corrected-dataset.json', corrected.model_dump(mode='json'))
    stage('corrected_overall_dataset_verified', corrected_rows=corrected.content['row_count'], corrected_plan_id=plan_id)
    panel = page.get_by_role('region', name='Review extracted dataset', exact=True)
    action({'type': 'approve_dataset', 'interrupt_id': event['id'], 'artifact': identity(event['artifact'])})
    panel.get_by_role('button', name='Approve', exact=True).click(timeout=timeout())
    stage('corrected_dataset_approved')
    state = next_event(event['id'], 'after-corrected-dataset-approval')
    final_store = capture('after-corrected-dataset-approval', state)
    new_plans = [p.model_dump(mode='json') for p in final_store.list_artifacts(kind='dataset_plan') if p.id not in prior_plan_ids]
    record(out / 'plans-after-corrected-approval.json', new_plans)
    bad = [p for p in new_plans if uses_diabetes(p['content'])]
    if bad:
        stage('goal_reversion_detected', regression='diabetes comparison plan appeared after the corrected dataset approval')
        raise AssertionError('The agent reintroduced diabetes references after approval of the overall-HbA1c dataset')
    event = state.get('active_interrupt')
    assert event and event['type'] == 'analysis_result_review', 'No overall analysis review followed the corrected dataset approval'
    analysis = final_store.require(event['artifact']['id'])
    assert analysis.content['dataset']['id'] == corrected.id
    assert analysis.content['dataset']['version'] == corrected.version
    record(out / 'pending-overall-analysis.json', analysis.model_dump(mode='json'))
    numbers = [float(n) for n in re.findall(r'-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?', analysis.content['output_text'].replace(',', ''))]
    assert any(math.isclose(number, reference_mean, abs_tol=.006) for number in numbers), 'Analysis output does not report the independently calculated overall weighted mean'
    stage('analysis_review_reached_after_overall_choice', analysis_id=analysis.id, manual_goal_verification_required=True)
    page.get_by_role('button', name='Approve Results', exact=True).click(timeout=timeout())
    state = next_event(event['id'], 'after-analysis-approval')
    completed = capture('completed-overall-analysis', state)
    assert not state.get('active_interrupt') and state['run']['state'] == 'done', 'The agent reopened review instead of completing the clarified analysis'
    saved = completed.require(analysis.id)
    assert saved.status == 'active' and saved.content == analysis.content
    assert completed.require(corrected.id).status == 'active'
    stage('clarified_analysis_approved_and_completed', manual_goal_verification_required=True)


if __name__ == '__main__':
    main('clarified_goal_reversion_reproduction', exercise_callback=exercise, initial_request=QUESTION,
         prepare_environment=prepare_environment, require_empty=True)
