#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import subprocess
import sys
import unittest
from pathlib import Path

from ctx.coro_translater import rewrite_promoted_identifiers


ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
TRANSLATOR = ROOT / 'ctx' / 'coro_translater.py'


class TranslatorRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for input_name in ('input4.c', 'input5.c', 'input6.c'):
            subprocess.run(
                [sys.executable, str(TRANSLATOR), str(TESTS / input_name)],
                cwd=ROOT,
                check=True,
                capture_output=True,
                text=True,
                encoding='utf-8',
            )

    def read_output(self, input_name, suffix):
        return (TESTS / f'{input_name}.c.coro{suffix}').read_text(encoding='utf-8')

    def test_input4_member_expressions_are_not_rewritten_as_locals(self):
        output = self.read_output('input4', '')
        header = self.read_output('input4', '.h')

        self.assertNotIn('_prv_data->', output)
        self.assertIn('my_imu.data.gyro.yaw * SC7U22_GYRO_PN500_SEN', output)
        self.assertIn('my_imu.data.accl.x * SC7U22_ACCL_PN4G_SEN', output)
        self.assertIn('my_imu.data.accl.z * SC7U22_ACCL_PN4G_SEN', output)
        self.assertNotIn('SC7U22_GYRO_PN500_SEN;', header)

    def test_input5_promoted_identifiers_are_rewritten_in_initializers(self):
        output = self.read_output('input5', '')

        self.assertIn('_prv_data->btn_new_val = _prv_data->btn_last_val;', output)
        self.assertIn('for(_prv_data->i = _prv_data->len - 1;', output)

    def test_promoted_rewriter_does_not_change_member_names_or_literals(self):
        expression = 'item.len + ptr->len + (len > 0) + "len" /* len */'

        self.assertEqual(
            rewrite_promoted_identifiers(expression, {'len'}),
            'item.len + ptr->len + (_prv_data->len > 0) + "len" /* len */',
        )

    def test_input6_switch_labels_survive_await_translation(self):
        output = self.read_output('input6', '')
        header = self.read_output('input6', '.h')

        for label in (
            'case LCD_CTRL_WRITE_CMD:',
            'case LCD_CTRL_WRITE_DATA:',
            'case LCD_CTRL_DELAY:',
            'case LCD_CTRL_OVER:',
            'default:',
        ):
            with self.subTest(label=label):
                self.assertIn(label, output)

        self.assertIn('uint32_t i;', header)
        self.assertNotIn('case LCD_CTRL_', header)
        self.assertIn('// __yield();', output)
        self.assertNotIn('/* BEGIN: 检测到 _yield 关键字，替换 */', output)
        self.assertEqual(output.count('/* BEGIN: 检测到 _await 关键字，替换 */'), 7)


if __name__ == '__main__':
    unittest.main()
