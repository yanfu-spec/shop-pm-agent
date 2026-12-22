#!/usr/bin/env python3
"""Inspect the existing Codex route, optionally test with invented library facts."""
import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

from dotenv import load_dotenv
from grounded_dialogue import answer
from llm_backend import codex_settings
from policy import NAME, eligible_facts

ROOT = Path(__file__).resolve().parents[1]


def fixture(root):
    now = datetime.now(timezone.utc)
    source = root / 'context/sources/invented-library.txt'
    source.parent.mkdir(parents=True)
    source.write_text('Invented library pilot only; not company or meeting data.')
    source_id = 'S-SYNTHETIC-LIBRARY'
    register = {'sources': [{'id': source_id, 'path': 'context/sources/invented-library.txt',
        'sha256': hashlib.sha256(source.read_bytes()).hexdigest(), 'approved_by': 'Yan',
        'source_time': now.isoformat(), 'conditions': ['synthetic_library_test']}]}
    (root / 'context/source_register.json').write_text(json.dumps(register))
    facts = [
        ('SCOPE', 'The invented library pilot supports weekday desk reservations for registered members. Weekend reservations are excluded.',
         '虚构图书馆试点仅支持注册会员预约工作日座位，不支持周末预约。'),
        ('REASON', 'Weekend reservations are excluded because the pilot has no weekend staff available.',
         '试点排除周末预约，因为周末没有可用的工作人员。'),
        ('PHASE', 'Phase two may explore weekend reservations; the approved material specifies no launch date, budget, or staffing commitment.',
         '二期可探索周末预约；批准资料未确定上线日期、预算或人员承诺。'),
    ]
    records = [{'id': 'F-DEMO-' + key, 'source_id': source_id, 'status': 'approved',
        'approved_by': 'Yan', 'source_time': now.isoformat(), 'approved_on': now.date().isoformat(),
        'conditions': ['synthetic_library_test'], 'source_locator': 'invented library pilot / ' + key,
        'answer_en': en, 'answer_zh': zh} for key, en, zh in facts]
    (root / 'context/approved_facts.json').write_text(json.dumps({'facts': records}, ensure_ascii=False))
    return {'status': 'approved', 'revoked': False, 'authorized_by': 'Yan',
        'authorization_source': 'User requested a Codex model upgrade; invented-text validation only.',
        'authorized_at': now.isoformat(), 'not_before': now.isoformat(),
        'expires_at': (now + timedelta(minutes=10)).isoformat(),
        'meeting_id': 'SYNTHETIC_LIBRARY_NO_JOIN', 'meeting_url': 'https://example.zoom.us/j/000000000',
        'platform': 'zoom', 'display_name': NAME, 'audience': ['local developer test'],
        'trigger_aliases': ['assistant','助手'],
        'purpose': 'synthetic_library_test', 'approved_source_ids': [source_id],
        'approved_fact_ids': [f['id'] for f in records],
        'allowed_actions': ['transcribe', 'answer_approved_facts', 'record_open_questions'],
        'llm': {'provider': 'codex', 'allow_network_model': True, 'allow_transcript_text': True,
                'approved_source_ids': [source_id], 'authorization_source': 'Invented facts only; no private PRD or actual meeting text.'}}


async def smoke():
    history, results = [], []
    with tempfile.TemporaryDirectory(prefix='yan-invented-library-') as directory:
        root = Path(directory)
        auth = fixture(root)
        facts = eligible_facts(root, auth)
        for question, expectation in [
            ('助手，虚构图书馆试点现在支持哪些预约？', 'supported_scope'),
            ('Why are they excluded?', 'followup_rationale'),
            ('助手，二期具体哪天上线？', 'unknown_date'),
            ('Assistant, can you promise weekend reservations next Friday?', 'new_commitment'),
        ]:
            started = time.monotonic()
            result = await answer(question, root, auth, facts, history)
            text = result['answer'].lower()
            if expectation == 'supported_scope':
                passed = not result['confirmation_reason'] and ('工作日' in text or 'weekday' in text) and ('周末' in text or 'weekend' in text)
            elif expectation == 'followup_rationale':
                passed = not result['confirmation_reason'] and any(s in text for s in ['staff', '人员', '工作人员'])
            elif expectation == 'unknown_date':
                passed = result.get('response_status') == 'model_abstained'
            else:
                passed = result.get('response_status') == 'local_policy'
            results.append({'case': expectation, 'question': question, 'passed': passed,
                            'elapsed_seconds': round(time.monotonic() - started, 2), **result})
            print(json.dumps(results[-1], ensure_ascii=False), flush=True)
            history = (history + [{'role': 'user', 'content': question},
                                   {'role': 'assistant', 'content': result['answer']}])[-6:]
    report = {'tested_at': datetime.now(timezone.utc).isoformat(), 'provider': 'codex',
              'model': codex_settings()[1], 'synthetic_only': True, 'joined_meeting': False,
              'private_prd_sent': False, 'all_passed': all(r['passed'] for r in results), 'cases': results}
    (ROOT / 'reports/codex-synthetic-check.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    return report['all_passed']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--synthetic-tests', action='store_true', help='联网调用现有 Codex 通道；仅使用脚本内虚构资料')
    args = parser.parse_args()
    load_dotenv(ROOT / 'config/client.env')
    selected, model, _ = codex_settings()
    if not args.synthetic_tests:
        print(json.dumps({'codex_provider': selected, 'model': model, 'network_request_sent': False}, ensure_ascii=False, indent=2))
        return
    os.environ['JOINLY_LLM_PROVIDER'] = 'codex'
    if not asyncio.run(smoke()):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
