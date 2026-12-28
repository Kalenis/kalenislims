# This file is part of lims_analysis_sheet module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.
"""Unit tests for the lookup of a notebook line among analysis sheets.

They check which row is chosen with stand-in records and an in-memory
cursor, so they need no database.
"""
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from trytond.modules.lims_analysis_sheet import function


class Cursor:

    def __init__(self, tables):
        self.tables = tables
        self.queries = 0

    def execute(self, query, params):
        self.queries += 1
        name, = [n for n in self.tables if '"%s"' % n in query]
        notebook_line, = params
        self.rows = [(compilation, id_)
            for id_, compilation, line in self.tables[name]
            if line == notebook_line]

    def fetchall(self):
        return self.rows


def analysis_sheet(compilation, table):
    return NS(compilation=NS(id=compilation,
            table=NS(id=table, name='table_%s' % table)))


class SheetDataLookupTestCase(unittest.TestCase):

    def find(self, sheets, tables, notebook_line=1):
        cursor = Cursor(tables)
        transaction = NS(connection=NS(cursor=lambda: cursor))
        with mock.patch.object(function, 'Transaction',
                return_value=transaction):
            result = function._find_sheet_data(sheets, NS(id=notebook_line))
        return result, cursor.queries

    def test_not_found(self):
        sheets = [analysis_sheet(i, 1) for i in range(600, 0, -1)]
        result, queries = self.find(sheets, {'table_1': [(1, 5, 2)]})
        self.assertEqual(result, (None, None))
        self.assertEqual(queries, 1)

    def test_no_sheets(self):
        self.assertEqual(self.find([], {}), ((None, None), 0))

    def test_first_sheet_wins(self):
        sheets = [analysis_sheet(9, 1), analysis_sheet(5, 1)]
        result, _ = self.find(sheets, {'table_1': [(1, 5, 1), (2, 9, 1)]})
        self.assertEqual(result, (1, 2))

    def test_first_sheet_wins_across_tables(self):
        sheets = [analysis_sheet(9, 2), analysis_sheet(5, 1)]
        result, queries = self.find(sheets, {
                'table_1': [(1, 5, 1)],
                'table_2': [(7, 9, 1)],
                })
        self.assertEqual(result, (2, 7))
        self.assertEqual(queries, 2)

    def test_first_row_of_sheet_wins(self):
        sheets = [analysis_sheet(9, 1)]
        result, _ = self.find(sheets, {'table_1': [(4, 9, 1), (3, 9, 1)]})
        self.assertEqual(result, (1, 3))

    def test_ignores_other_sheets(self):
        sheets = [analysis_sheet(5, 1)]
        result, _ = self.find(sheets, {'table_1': [(1, 5, 1), (2, 9, 1)]})
        self.assertEqual(result, (1, 1))


def suite():
    return unittest.defaultTestLoader.loadTestsFromTestCase(
        SheetDataLookupTestCase)
