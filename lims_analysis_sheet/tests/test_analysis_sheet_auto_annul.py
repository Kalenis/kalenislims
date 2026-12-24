# This file is part of lims_analysis_sheet module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.
"""Unit tests for the automatic annulment of analysis sheets.

These exercise the decision logic only (configuration flag, candidate
sheets, pending lines) with stand-in records, so they need no database.
"""
import contextlib
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from trytond.modules.lims_analysis_sheet import sheet


def nb_line(annulled=True, template=7, sample='26-0001/01'):
    return NS(annulled=annulled, fraction=NS(sample=NS(number=sample)),
        get_analysis_sheet_template=lambda: template)


class Record(NS):

    def __hash__(self):
        return hash(self.id)

    def __eq__(self, other):
        return isinstance(other, Record) and other.id == self.id


def analysis_sheet(id_, rows):
    return Record(id=id_, rows=rows,
        compilation=NS(id=id_, table=NS(id=id_)))


class AutoAnnulTestCase(unittest.TestCase):

    def run_annul(self, lines, sheets, enabled=True):
        config = NS(analysis_sheet_auto_annul=enabled)
        current = {}

        class Data:
            @staticmethod
            def search(domain, count=False):
                rows = [l for l in current['sheet'].rows if l is not None]
                if ('notebook_line.annulled', '=', False) in domain:
                    rows = [l for l in rows if not l.annulled]
                if count:
                    return len(rows)
                return [NS(notebook_line=l) for l in rows]

        @contextlib.contextmanager
        def set_context(**kwargs):
            current['sheet'] = next(s for s in sheets
                if s.compilation.table.id == kwargs['lims_interface_table'])
            yield

        models = {
            'lims.configuration': lambda id_: config,
            'lims.interface.data': Data,
            }
        pool = mock.Mock()
        pool.get.side_effect = lambda name: models[name]
        transaction = mock.Mock()
        transaction.set_context.side_effect = set_context

        Sheet = mock.Mock()
        Sheet.search.return_value = sheets
        with mock.patch.object(sheet, 'Pool', return_value=pool), \
                mock.patch.object(sheet, 'Transaction',
                    return_value=transaction):
            sheet.AnalysisSheet.annul_sheets_without_pending_lines.__func__(
                Sheet, lines)
        return Sheet

    def annulled(self, Sheet):
        if not Sheet.annul.called:
            return set()
        return {s.id for s in Sheet.annul.call_args[0][0]}

    def test_disabled_does_nothing(self):
        Sheet = self.run_annul([nb_line()],
            [analysis_sheet(1, [nb_line()])], enabled=False)
        Sheet.search.assert_not_called()
        Sheet.annul.assert_not_called()

    def test_all_lines_annulled(self):
        Sheet = self.run_annul([nb_line()],
            [analysis_sheet(1, [nb_line(), nb_line()])])
        self.assertEqual(self.annulled(Sheet), {1})

    def test_pending_line_keeps_sheet(self):
        Sheet = self.run_annul([nb_line()],
            [analysis_sheet(1, [nb_line(), nb_line(annulled=False)])])
        Sheet.annul.assert_not_called()

    def test_only_complete_sheets(self):
        Sheet = self.run_annul([nb_line()], [
                analysis_sheet(1, [nb_line()]),
                analysis_sheet(2, [nb_line(annulled=False)]),
                ])
        self.assertEqual(self.annulled(Sheet), {1})

    def test_rows_without_notebook_line_are_ignored(self):
        Sheet = self.run_annul([nb_line()],
            [analysis_sheet(1, [None, nb_line()])])
        self.assertEqual(self.annulled(Sheet), {1})

    def test_empty_sheet_is_kept(self):
        Sheet = self.run_annul([nb_line()], [analysis_sheet(1, [])])
        Sheet.annul.assert_not_called()

    def test_line_without_template(self):
        Sheet = self.run_annul([nb_line(template=None)],
            [analysis_sheet(1, [nb_line()])])
        Sheet.search.assert_not_called()
        Sheet.annul.assert_not_called()

    def test_search_once_per_template_and_sample(self):
        Sheet = self.run_annul(
            [nb_line(), nb_line(), nb_line(sample='26-0001/02')],
            [analysis_sheet(1, [nb_line()])])
        self.assertEqual(Sheet.search.call_count, 2)
        domain = Sheet.search.call_args[0][0]
        self.assertIn(('state', 'in', ['draft', 'active']), domain)


def suite():
    return unittest.TestLoader().loadTestsFromTestCase(AutoAnnulTestCase)
