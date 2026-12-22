import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from meeting_agent import choose_answer


class ApprovedAnswerTests(unittest.TestCase):
    def setUp(self):
        self.facts={
            'F-GENERAL':{'id':'F-GENERAL','keywords':['本期包含'],
                         'answer_zh':'一般范围说明','answer_en':'General scope'},
            'F-DEFERRED':{'id':'F-DEFERRED','keywords':['free shipping','fast delivery'],
                          'answer_zh':'这两项不在本期','answer_en':'These two are out of this phase'}}

    def test_specific_approved_answer_does_not_wait_for_model(self):
        with patch('meeting_agent.model_select',side_effect=AssertionError('Model should not run')):
            answer,ids,reason=asyncio.run(choose_answer('助手，本期包含 Free Shipping 和 Fast Delivery 吗？',self.facts))
        self.assertEqual(ids,['F-DEFERRED'])
        self.assertIn('这两项不在本期',answer)
        self.assertIsNone(reason)

    def test_commitment_checks_run_before_keyword_matching(self):
        with patch('meeting_agent.model_select',side_effect=AssertionError('Model should not run')):
            _,ids,reason=asyncio.run(choose_answer('Can you promise Free Shipping next week?',self.facts))
        self.assertEqual(ids,[])
        self.assertIsNotNone(reason)

    def test_unsupported_question_is_referred(self):
        with patch('meeting_agent.model_select',return_value=[]):
            _,ids,reason=asyncio.run(choose_answer('What is the meeting owner phone number?',self.facts))
        self.assertEqual(ids,[])
        self.assertIsNotNone(reason)


if __name__=='__main__':unittest.main()
