# This file is part of lims_analysis_sheet module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.

try:
    from trytond.modules.lims_analysis_sheet.tests.test_analysis_sheet \
        import suite as _analysis_sheet_suite
    from trytond.modules.lims_analysis_sheet.tests.test_interface_integrity \
        import suite as _integrity_suite
    from trytond.modules.lims_analysis_sheet.tests.\
        test_analysis_sheet_requirements import suite as _requirements_suite
    from trytond.modules.lims_analysis_sheet.tests.\
        test_analysis_sheet_auto_annul import suite as _auto_annul_suite
    from trytond.modules.lims_analysis_sheet.tests.\
        test_sheet_data_lookup import suite as _data_lookup_suite
except ImportError:
    from .test_analysis_sheet import suite as _analysis_sheet_suite
    from .test_interface_integrity import suite as _integrity_suite
    from .test_analysis_sheet_requirements import \
        suite as _requirements_suite
    from .test_analysis_sheet_auto_annul import suite as _auto_annul_suite
    from .test_sheet_data_lookup import suite as _data_lookup_suite


def suite():
    s = _analysis_sheet_suite()
    s.addTests(_integrity_suite())
    s.addTests(_requirements_suite())
    s.addTests(_auto_annul_suite())
    s.addTests(_data_lookup_suite())
    return s


__all__ = ['suite']
