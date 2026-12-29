# This file is part of lims_account_invoice module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.
"""Unit tests for the invoice lines of fractions whose type changes.

They use stand-in records, so they need no database.
"""
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from trytond.modules.lims_account_invoice import lims


class FractionTypeTestCase(unittest.TestCase):

    def change_type(self, invoiceable, services=('lims.service,7',),
            lines=('line',), settlement=False):
        fraction = NS(id=1, type=NS(invoiceable=invoiceable))
        Fraction = NS(_get_not_invoiceable_fractions=lambda fractions: [
                f.id for f in fractions if not f.type.invoiceable])
        Service = mock.Mock()
        Service.search.return_value = list(services)
        InvoiceLine = mock.Mock(spec=['search', 'delete']
            + (['settlement'] if settlement else []))
        InvoiceLine.search.return_value = list(lines)
        pool = {
            'lims.service': Service,
            'account.invoice.line': InvoiceLine,
            }
        with mock.patch.object(lims, 'Pool', return_value=pool), \
                mock.patch.object(lims, 'Transaction') as transaction:
            transaction.return_value.set_context = mock.MagicMock()
            lims.Fraction.delete_not_invoiceable_lines.__func__(
                Fraction, [fraction])
        return InvoiceLine

    def test_not_invoiceable(self):
        InvoiceLine = self.change_type(False)
        InvoiceLine.search.assert_called_once_with([
            ('origin', 'in', ['lims.service,7']),
            ('invoice', '=', None),
            ])
        InvoiceLine.delete.assert_called_once_with(['line'])

    def test_settled_lines_are_kept(self):
        InvoiceLine = self.change_type(False, settlement=True)
        clause, = InvoiceLine.search.call_args[0]
        self.assertIn(('settlement', '=', None), clause)
        self.assertIn(('settlement_target', '=', None), clause)

    def test_invoiceable(self):
        InvoiceLine = self.change_type(True)
        InvoiceLine.search.assert_not_called()
        InvoiceLine.delete.assert_not_called()

    def test_without_services(self):
        InvoiceLine = self.change_type(False, services=())
        InvoiceLine.delete.assert_not_called()

    def test_without_lines(self):
        InvoiceLine = self.change_type(False, lines=())
        InvoiceLine.delete.assert_not_called()

    def became_invoiceable(self, invoiceable=True, confirmed=True,
            entry_state='ongoing'):
        fraction = NS(id=1, type=NS(invoiceable=invoiceable),
            confirmed=confirmed, sample=NS(entry=NS(state=entry_state)))
        Fraction = mock.Mock()
        Fraction.browse.return_value = [fraction]
        with mock.patch.object(lims, 'Transaction') as transaction:
            transaction.return_value.set_context = mock.MagicMock()
            lims.Fraction.create_missing_invoice_lines.__func__(
                Fraction, {1})
        return Fraction.create_invoice_lines.called

    def test_became_invoiceable(self):
        self.assertTrue(self.became_invoiceable())
        self.assertTrue(self.became_invoiceable(
                confirmed=False, entry_state='pending'))

    def test_became_invoiceable_before_confirmation(self):
        self.assertFalse(self.became_invoiceable(
                confirmed=False, entry_state='draft'))

    def test_still_not_invoiceable(self):
        self.assertFalse(self.became_invoiceable(invoiceable=False))


def suite():
    return unittest.TestLoader().loadTestsFromTestCase(FractionTypeTestCase)
