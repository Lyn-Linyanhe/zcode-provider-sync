"""Tk integration checks against synthetic configuration, no real credentials."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import sync
from test_regressions import fixture


class UITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'config.json'
        data = fixture()
        data['config']['providerConfigRules']['providerRules'].append({
            'providerId': 'other', 'providerName': 'Other', 'config': {
                'access': {'apiKey': 'test-only'}, 'api': {'type': 'openai-chat-completions', 'baseUrl': 'https://example.invalid'},
                'personalModelIds': ['z']}})
        self.path.write_text(json.dumps(data), encoding='utf-8')
        self.patch = patch.object(app, 'DEFAULT_CONFIG', self.path)
        self.patch.start()
        self._real_schedule_probe = app.App._schedule_capability_probe
        self.schedule_patch = patch.object(app.App, '_schedule_capability_probe', return_value=None)
        self.schedule_patch.start()
        self.root = app.App()
        self.root.update()
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(args)

    def tearDown(self):
        app.Popup.close()
        self.root.destroy()
        self.schedule_patch.stop()
        self.patch.stop()
        self.tmp.cleanup()
        self.assertEqual([], self.errors)

    def test_loaded_values_and_noop_save(self):
        row = self.root.rows[0]
        self.assertEqual(['custom', 'high'], row['checked'])
        self.assertFalse(self.root._is_dirty())
        self.assertTrue(self.root.on_save())
        cfg = sync.model_rules(sync.load_config(self.path))[0]['config']
        self.assertNotIn('contextWindow', cfg.get('properties', {}))
        self.assertEqual(['custom', 'high'], cfg['optionSpecs']['reasoningLevel']['values'])
        self.assertFalse(self.root._is_dirty())

    def test_manual_clear_survives_fetch(self):
        row = self.root.rows[0]
        row['max'].set('900')
        row['max'].set('')
        row['ctx'].set('100')
        row['ctx'].set('')
        row['checked'] = []
        row['touched'].add('reason')
        self.root._sync_default_drop(row, source='checks')
        self.root.catalog = [{'id': 'a', 'contextWindow': 5000, 'maxOutputTokens': 1000, 'reasoningValues': ['high']}]
        self.root._autofill_rows_from_catalog()
        self.assertEqual('', row['ctx'].get())
        self.assertEqual('', row['max'].get())
        self.assertEqual([], row['checked'])

    def test_change_model_updates_auto_but_keeps_manual(self):
        self.root.add_blank_row()
        row = self.root.rows[-1]
        self.root.catalog = [{'id': 'fresh-a', 'contextWindow': 1000, 'maxOutputTokens': 100},
                             {'id': 'fresh-b', 'contextWindow': 2000, 'maxOutputTokens': 200}]
        row['id'].set('fresh-a')
        self.root.on_model_picked(row)
        self.assertEqual('1000', row['ctx'].get())
        row['max'].set('77')
        row['id'].set('fresh-b')
        self.root.on_model_picked(row)
        self.assertEqual('2000', row['ctx'].get())
        self.assertEqual('77', row['max'].get())

    def test_external_change_blocked_in_ui(self):
        data = sync.load_config(self.path)
        data['config']['providerOrder'].append('external')
        self.path.write_text(json.dumps(data), encoding='utf-8')
        before = self.path.read_bytes()
        self.assertFalse(self.root.on_save())
        self.assertIn('其他窗口', self.root.status.get())
        self.assertEqual(before, self.path.read_bytes())

    def test_cancel_navigation_keeps_draft(self):
        self.root.rows[0]['ctx'].set('1234')
        with patch.object(app.messagebox, 'askyesnocancel', return_value=None) as prompt:
            self.root.select_provider('other')
            self.assertTrue(prompt.called)
        self.assertEqual('p', self.root.provider_id.get())
        self.assertEqual('1234', self.root.rows[0]['ctx'].get())
        self.root.select_provider('p')
        self.assertEqual('1234', self.root.rows[0]['ctx'].get())

    def test_bad_reload_keeps_display_and_error(self):
        self.path.write_text('{bad', encoding='utf-8')
        self.root.reload_click()
        self.assertIn('读取失败', self.root.status.get())
        self.assertEqual('a', self.root.rows[0]['id'].get())

    def test_empty_rows_reused_and_last_delete_is_empty(self):
        self.root.add_blank_row()
        self.root.add_blank_row()
        self.assertEqual(1, sum(not r['id'].get() for r in self.root.rows))
        for row in list(self.root.rows):
            self.root.remove_row(row['frame'])
        self.root.update()
        self.assertEqual([], self.root.rows)
        self.assertTrue(self.root.empty.winfo_ismapped())

    def test_default_not_added_without_confirmation(self):
        row = self.root.rows[0]
        with patch.object(app.messagebox, 'askyesno', return_value=False):
            self.root._on_default_picked(row, '极致')
        self.assertNotIn('ultra', row['checked'])
        with patch.object(app.messagebox, 'askyesno', return_value=True):
            self.root._on_default_picked(row, '极致')
        self.assertIn('ultra', row['checked'])
        self.assertEqual('ultra', self.root._ordered_checks(row)[-1])

    def test_minimum_window_keeps_model_list_usable(self):
        self.root.geometry('1280x820')
        self.root.update()
        self.assertGreaterEqual(self.root.canvas.winfo_height(), 200)
        row = self.root.rows[0]
        list_bottom = self.root.canvas.winfo_rooty() + self.root.canvas.winfo_height()
        self.assertLessEqual(row['frame'].winfo_rooty() + row['frame'].winfo_height(), list_bottom)
        self.assertGreaterEqual(row['right'].winfo_rootx(), self.root.canvas.winfo_rootx())
        self.root.geometry('1680x1040')
        self.root.update()
        self.assertFalse(self.root._page_compact)

    def test_tooltip_single_instance_and_short_layout(self):
        self.root.catalog_ids = ['accounts/fireworks/models/' + 'very-long-model-' * 5]
        self.root.refresh_row_catalog()
        row = self.root.rows[0]
        row['id'].set(self.root.catalog_ids[0])
        self.root._update_name_col()
        tip = row['drop'].label._model_tip
        for _ in range(10):
            self.root._update_name_col()
        self.assertIs(tip, row['drop'].label._model_tip)
        self.assertEqual(row['id'].get(), tip.text())
        self.root.geometry('1280x820')
        self.root.update()
        self.assertTrue(row['compact'])
        self.assertLessEqual(row['right'].winfo_rootx() + row['right'].winfo_width(),
                             self.root.canvas.winfo_rootx() + self.root.canvas.winfo_width())

    def test_dialog_noop_preserves_auto_source_and_cleared_map(self):
        self.root.add_blank_row()
        row = self.root.rows[-1]
        row['id'].set('fresh-a')
        self.root.catalog = [{'id': 'fresh-a', 'contextWindow': 1000, 'maxOutputTokens': 100},
                             {'id': 'fresh-b', 'contextWindow': 2000}]
        self.root.on_model_picked(row)
        row['meta']['reasoningMap'] = 'old-map'
        row['reasoningMap'] = None
        row['mapChanged'] = True
        dialog = app.ModelEditDialog(self.root, row)
        self.assertEqual('', dialog.map_text.get('1.0', 'end').strip())
        dialog._save()
        self.assertEqual(set(), row['touched'])
        row['id'].set('fresh-b')
        self.root.on_model_picked(row)
        self.assertEqual('2000', row['ctx'].get())
        self.assertIsNone(row['reasoningMap'])

    def test_dialog_noop_keeps_unknown_order(self):
        row = self.root.rows[0]
        dialog = app.ModelEditDialog(self.root, row)
        dialog._save()
        self.assertEqual(['custom', 'high'], row['checked'])
        self.assertFalse(self.root._is_dirty())

    def test_dialog_cancel_and_fixed_footer(self):
        row = self.root.rows[0]
        dialog = app.ModelEditDialog(self.root, row)
        self.root.update()
        dialog.geometry('800x600')
        self.root.update()
        self.assertLessEqual(dialog.dialog_footer.winfo_rooty() + dialog.dialog_footer.winfo_height(),
                             dialog.winfo_rooty() + dialog.winfo_height())
        dialog.ctx_entry.delete(0, 'end')
        dialog.ctx_entry.insert(0, '888')
        dialog.destroy()
        self.assertEqual('', row['ctx'].get())

    def test_dialog_model_change_refills_untouched_auto_fields(self):
        row = self.root.rows[0]
        self.root.catalog = [
            {'id': 'a', 'contextWindow': 1111, 'maxOutputTokens': 111},
            {'id': 'fresh-b', 'contextWindow': 2000, 'maxOutputTokens': 200,
             'reasoningValues': ['low', 'high']},
        ]
        self.root._fill_row_info(row, notify=False)
        self.assertEqual('1111', row['ctx'].get())
        self.assertEqual('111', row['max'].get())
        self.assertEqual(['custom', 'high'], row['checked'])
        dialog = app.ModelEditDialog(self.root, row)
        dialog.id_entry.delete(0, 'end')
        dialog.id_entry.insert(0, 'fresh-b')
        dialog._save()
        self.root.update()
        self.assertEqual('fresh-b', row['id'].get())
        self.assertEqual('2000', row['ctx'].get())
        self.assertEqual('200', row['max'].get())
        self.assertEqual(['low', 'high'], row['checked'])
        self.assertIsNone(row.get('reasoningMap'))
        self.assertTrue(row.get('mapChanged'))

    def test_dialog_model_change_keeps_manual_clear(self):
        row = self.root.rows[0]
        self.root.catalog = [
            {'id': 'a', 'contextWindow': 1111, 'maxOutputTokens': 111},
            {'id': 'fresh-b', 'contextWindow': 2000, 'maxOutputTokens': 200,
             'reasoningValues': ['low', 'high']},
        ]
        self.root._fill_row_info(row, notify=False)
        self.assertEqual('1111', row['ctx'].get())
        dialog = app.ModelEditDialog(self.root, row)
        dialog.id_entry.delete(0, 'end')
        dialog.id_entry.insert(0, 'fresh-b')
        dialog.ctx_entry.delete(0, 'end')
        dialog._save()
        self.root.update()
        self.assertEqual('', row['ctx'].get())
        self.assertEqual('200', row['max'].get())
        self.assertEqual(['low', 'high'], row['checked'])

    def test_stale_reasoning_source_is_removed_on_model_change(self):
        row = self.root.rows[0]
        row['checked'] = []
        row['touched'].discard('reason')
        self.root.catalog = [{'id': 'a', 'reasoningValues': ['low', 'high']}]
        self.root._fill_row_info(row, notify=False)
        self.assertIn('reason', row['sources'])
        self.root.catalog = [{'id': 'fresh-x'}]
        row['id'].set('fresh-x')
        self.root._fill_row_info(row, notify=False)
        self.assertEqual([], row['checked'])
        self.assertNotIn('reason', row['sources'])

    def test_catalog_image_capability_updates_meta_and_badge(self):
        row = self.root.rows[0]
        self.root.catalog = [{'id': 'a', 'supportsImage': True, 'supportsVideo': True}]
        self.root._fill_row_info(row, notify=False)
        self.assertTrue(row['meta']['supportsImage'])
        self.assertTrue(row['meta']['inputVideo'])
        self.assertTrue(row['vis_badge'].winfo_manager())

    def test_collected_models_includes_catalog_video(self):
        row = self.root.rows[0]
        self.root.catalog = [{'id': 'a', 'supportsVideo': True}]
        self.assertTrue(self.root.collected_models()[0]['supportsVideo'])

    def test_probe_results_update_extras_dialog_and_saved_config(self):
        row = self.root.rows[0]
        self.root.catalog = [{'id': 'a', 'supportsImage': True, 'supportsVideo': True,
                              'supportsAudio': True}]
        self.root._fill_row_info(row, notify=False)
        result = {'ok': True, 'results': {
            'image': {'supported': True, 'reason': 'ok'},
            'video': {'supported': True, 'reason': 'ok'},
            'audio': {'supported': False, 'reason': 'Unsupported audio.'},
        }}
        self.root._apply_capability_probe(row, 'a', result)
        self.assertEqual({'image': True, 'video': True, 'audio': False, 'pdf': False,
                          'structured': False, 'webSearch': False, 'midConv': False},
                         row['extras'])
        self.assertFalse(row.get('extrasChanged'))
        self.assertEqual({'image': True, 'video': True, 'audio': False},
                         row['probedCapabilities'])
        self.assertFalse(row['meta']['inputAudio'])
        dialog = app.ModelEditDialog(self.root, row)
        self.assertTrue(dialog.var_image.get())
        self.assertTrue(dialog.var_video.get())
        self.assertFalse(dialog.var_audio.get())
        dialog.destroy()
        self.assertTrue(self.root.on_save())
        rule = sync.model_rules(sync.load_config(self.path))[0]
        fmt = rule['config']['properties']['inputFormat']
        self.assertTrue(fmt['supportsImage'])
        self.assertTrue(fmt['supportsVideo'])
        self.assertFalse(fmt['supportsAudio'])

    def test_model_pick_triggers_capability_probe(self):
        row = self.root.rows[0]
        self.root.on_model_picked(row)
        self.root._schedule_capability_probe.assert_called_once_with(row)

    def test_probe_worker_result_is_delivered_and_cached(self):
        row = self.root.rows[0]
        result = {'ok': True, 'results': {
            'image': {'supported': True, 'reason': 'ok'},
            'video': {'supported': True, 'reason': 'ok'},
            'audio': {'supported': False, 'reason': 'Unsupported audio.'},
        }}
        with patch.object(app, 'probe_model_capabilities', return_value=result) as probe:
            self._real_schedule_probe(self.root, row)
            self.assertTrue(row['probing'])
            deadline = time.monotonic() + 3
            while row.get('probing') and time.monotonic() < deadline:
                self.root.update()
                time.sleep(0.01)
            self.assertFalse(row['probing'])
            self.assertEqual(1, probe.call_count)
            self.assertTrue(row['extras']['image'])
            self.assertTrue(row['extras']['video'])
            self.assertFalse(row['extras']['audio'])
            self._real_schedule_probe(self.root, row)
            self.assertEqual(1, probe.call_count)

    def test_fetch_worker_result_is_delivered_on_main_thread(self):
        with patch.object(app, 'fetch_models',
                          return_value=('https://example.invalid/models',
                                        [{'id': 'remote-a', 'contextWindow': 4096}])):
            self.root.on_fetch()
            self.assertTrue(self.root.fetching)
            deadline = time.monotonic() + 3
            while self.root.fetching and time.monotonic() < deadline:
                self.root.update()
                time.sleep(0.01)
        self.assertFalse(self.root.fetching)
        self.assertEqual(['remote-a'], self.root.catalog_ids)
        self.assertEqual(4096, self.root.catalog[0]['contextWindow'])

    def test_fetch_result_discarded_if_form_changed_while_waiting(self):
        gen = self.root.fetch_gen + 1
        self.root.fetch_gen = gen
        self.root.fetching = True
        self.root.fetch_provider = self.root.provider_id.get()
        self.root.fetch_target = self.root._provider_target()
        self.root.base_url.set('https://changed.invalid')
        self.root.on_fetch_ok(gen, 'https://example.invalid/models', [{'id': 'stale'}])
        self.assertFalse(self.root.fetching)
        self.assertEqual([], self.root.catalog)
        self.assertIn('已变更', self.root.status.get())
        self.assertEqual('normal', str(self.root.fetch_btn.cget('state')))

    def test_test_result_discarded_if_form_changed_while_waiting(self):
        row = self.root.rows[0]
        btn = row['test_btn']
        btn.set_enabled(False)
        target = (self.root.view_gen, *self.root._provider_target(), 'a')
        self.root.base_url.set('https://changed.invalid')
        with patch.object(self.root, 'flash_status') as flash:
            self.root.on_test_row_done(
                row, 'a', {'ok': True, 'elapsed': 0.1, 'reason': '正常'}, 'p', target
            )
        self.assertFalse(flash.called)
        self.assertTrue(btn.enabled)


if __name__ == '__main__':
    unittest.main()
