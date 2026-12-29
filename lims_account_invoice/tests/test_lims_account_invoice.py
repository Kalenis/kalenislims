# This file is part of lims_account_invoice module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.
import unittest

import trytond.tests.test_tryton
from trytond.tests.test_tryton import ModuleTestCase

from . import test_fraction_type


class LimsTestCase(ModuleTestCase):
    'Test lims_account_invoice module'
    module = 'lims_account_invoice'


def suite():
    suite = trytond.tests.test_tryton.suite()
    suite.addTests(unittest.TestLoader().loadTestsFromTestCase(
            LimsTestCase))
    suite.addTests(test_fraction_type.suite())
    return suite
