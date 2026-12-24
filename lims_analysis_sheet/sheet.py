# This file is part of lims_analysis_sheet module for Tryton.
# The COPYRIGHT file at the top level of this repository contains
# the full copyright notices and license terms.
import re
import formulas
import schedula
import functools
from itertools import chain
from io import StringIO, BytesIO
from decimal import Decimal
from datetime import datetime, date
from sql import Table, Column, Literal, Null
from sql.aggregate import Count
from sql.conditionals import Coalesce
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font

from trytond.model import Workflow, ModelView, ModelSQL, DeactivableMixin, \
    fields, Unique
from trytond.wizard import Wizard, StateTransition, StateView, StateAction, \
    Button
from trytond.pool import Pool
from trytond.pyson import PYSONEncoder, Eval, Bool, If
from trytond.transaction import Transaction
from trytond.tools import grouped_slice
from trytond.report import Report
from trytond.exceptions import UserError
from trytond.i18n import gettext
from trytond.modules.lims_interface.interface import str2date, \
    get_model_resource, FIELD_TYPE_PYTHON
from trytond.modules.lims_interface.data import ALLOWED_RESULT_TYPES


class TemplateAnalysisSheet(DeactivableMixin, ModelSQL, ModelView):
    'Analysis Sheet Template'
    __name__ = 'lims.template.analysis_sheet'

    interface = fields.Many2One('lims.interface', 'Device Interface',
        required=True, domain=[
            ('kind', '=', 'template'),
            ('state', '=', 'active')],
        states={'readonly': Bool(Eval('interface'))})
    name = fields.Char('Name', required=True)
    analysis = fields.One2Many('lims.template.analysis_sheet.analysis',
        'template', 'Analysis', states={'required': Bool(Eval('active'))},
        context={'interface_id': Eval('interface')},
        depends=['interface', 'active'])
    comments = fields.Text('Comments')
    pending_fractions = fields.Function(fields.Integer('Pending fractions'),
        'get_fields')
    urgent = fields.Function(fields.Boolean('Urgent'), 'get_fields',
        searcher='search_urgent')
    report = fields.Many2One('ir.action.report', 'Report',
        domain=[
            ('model', '=', 'lims.analysis_sheet'),
            ('report_name', 'ilike', 'lims.analysis_sheet.report%%'),
            ])
    controls_required = fields.Boolean('Requires Controls')
    controls_allowed = fields.MultiSelection([
        ('con', 'Control'),
        ('bmz', 'BMZ'),
        ('rm', 'RM'),
        ('bre', 'BRE'),
        ('mrt', 'MRT'),
        ('coi', 'COI'),
        ('mrc', 'MRC'),
        ('sla', 'SLA'),
        ('itc', 'ITC'),
        ('itl', 'ITL'),
        ], 'Controls allowed', sort=False,
        states={'required': Bool(Eval('controls_required'))},
        depends=['controls_required'])

    @staticmethod
    def default_report():
        ActionReport = Pool().get('ir.action.report')
        report = ActionReport.search([
            ('model', '=', 'lims.analysis_sheet'),
            ('report_name', '=', 'lims.analysis_sheet.report'),
            ])
        return report and report[0].id or None

    @fields.depends('interface', '_parent_interface.name')
    def on_change_with_name(self, name=None):
        if self.interface:
            return self.interface.name

    # Lookup order: the most specific mapping wins. A criterion missing from
    # a step must be NULL in the mapping for that step to match.
    _template_lookup_order = (
        ('method', 'product_type', 'matrix'),
        ('method', 'product_type'),
        ('method', 'matrix'),
        ('product_type', 'matrix'),
        ('product_type',),
        ('matrix',),
        ('method',),
        (),
        )

    @classmethod
    def get_template(cls, analysis_id, method_id=None, product_type_id=None,
            matrix_id=None):
        'Return the id of the template for the combination, or None'
        cursor = Transaction().connection.cursor()
        TemplateAnalysis = Pool().get('lims.template.analysis_sheet.analysis')

        values = {
            'method': method_id,
            'product_type': product_type_id,
            'matrix': matrix_id,
            }
        for criteria in cls._template_lookup_order:
            if any(values[c] is None for c in criteria):
                continue
            where = ['t.active IS TRUE', 'ta.analysis = %s']
            params = [analysis_id]
            for name in ('method', 'product_type', 'matrix'):
                if name in criteria:
                    where.append('ta.%s = %%s' % name)
                    params.append(values[name])
                else:
                    where.append('ta.%s IS NULL' % name)
            cursor.execute('SELECT t.id '
                'FROM "' + cls._table + '" t '
                    'INNER JOIN "' + TemplateAnalysis._table + '" ta '
                    'ON t.id = ta.template '
                'WHERE ' + ' AND '.join(where), params)
            template = cursor.fetchone()
            if template:
                return template[0]
        return None

    def interface_ready(self):
        'An interface is usable only when active and its table has columns'
        Field = Pool().get('lims.interface.table.field')
        interface = self.interface
        if not interface or interface.state != 'active' or not interface.table:
            return False
        return bool(Field.search([
            ('table', '=', interface.table.id),
            ], limit=1))

    def check_interface_ready(self):
        if not self.interface_ready():
            raise UserError(gettext(
                'lims_analysis_sheet.msg_template_interface_not_ready',
                template=self.rec_name,
                interface=self.interface.rec_name))

    @classmethod
    def get_fields(cls, records, names):
        context = Transaction().context
        cursor = Transaction().connection.cursor()
        pool = Pool()
        PlanificationServiceDetail = pool.get(
            'lims.planification.service_detail')
        PlanificationDetail = pool.get('lims.planification.detail')
        Planification = pool.get('lims.planification')
        NotebookLine = pool.get('lims.notebook.line')
        Notebook = pool.get('lims.notebook')
        Fraction = pool.get('lims.fraction')
        Sample = pool.get('lims.sample')
        EntryDetailAnalysis = pool.get('lims.entry.detail.analysis')
        Analysis = pool.get('lims.analysis')
        Template = pool.get('lims.template.analysis_sheet')
        TemplateAnalysis = pool.get('lims.template.analysis_sheet.analysis')

        result = {
            'urgent': dict((r.id, False) for r in records),
            'pending_fractions': dict((r.id, 0) for r in records),
            }

        date_from = context.get('date_from') or str(date.min)
        date_to = context.get('date_to') or str(date.max)
        if not (date_from and date_to):
            return result

        cursor.execute('SELECT nl.id '
            'FROM "' + NotebookLine._table + '" nl '
                'INNER JOIN "' + PlanificationServiceDetail._table +
                '" psd ON psd.notebook_line = nl.id '
                'INNER JOIN "' + PlanificationDetail._table + '" pd '
                'ON psd.detail = pd.id '
                'INNER JOIN "' + Planification._table + '" p '
                'ON pd.planification = p.id '
            'WHERE p.state = \'preplanned\'')
        planned_lines = [x[0] for x in cursor.fetchall()]
        planned_lines_ids = ', '.join(str(x) for x in [0] + planned_lines)
        preplanned_where = 'AND nl.id NOT IN (%s) ' % planned_lines_ids

        dates_where = ''
        dates_where += ('AND ad.confirmation_date::date >= \'%s\'::date ' %
            date_from)
        dates_where += ('AND ad.confirmation_date::date <= \'%s\'::date ' %
            date_to)

        sql_select = (
            'SELECT nl.analysis, nl.method, s.product_type, s.matrix, '
            'nl.urgent, f.id ')
        sql_from = (
            'FROM "' + NotebookLine._table + '" nl '
            'INNER JOIN "' + Analysis._table + '" nla '
            'ON nla.id = nl.analysis '
            'INNER JOIN "' + Notebook._table + '" n '
            'ON n.id = nl.notebook '
            'INNER JOIN "' + Fraction._table + '" f '
            'ON f.id = n.fraction '
            'INNER JOIN "' + Sample._table + '" s '
            'ON s.id = f.sample '
            'INNER JOIN "' + EntryDetailAnalysis._table + '" ad '
            'ON ad.id = nl.analysis_detail ')
        sql_where = (
            'WHERE ad.plannable = TRUE '
            'AND nl.start_date IS NULL '
            'AND nl.annulled = FALSE '
            'AND nla.behavior != \'internal_relation\' ' +
            preplanned_where + dates_where)
        params = []

        if context.get('laboratory'):
            sql_where += 'AND nl.laboratory = %s '
            params.append(context.get('laboratory'))
        if context.get('department'):
            sql_where += 'AND nl.department = %s '
            params.append(context.get('department'))

        with Transaction().set_user(0):
            cursor.execute(sql_select + sql_from + sql_where, tuple(params))
        notebook_lines = cursor.fetchall()
        if not notebook_lines:
            return result

        templates = {}
        for nl in notebook_lines:
            cursor.execute('SELECT t.id '
                'FROM "' + Template._table + '" t '
                    'INNER JOIN "' + TemplateAnalysis._table + '" ta '
                    'ON t.id = ta.template '
                'WHERE t.active IS TRUE '
                    'AND ta.analysis = %s '
                    'AND (ta.method = %s OR ta.method IS NULL) '
                    'AND (ta.product_type = %s OR ta.product_type IS NULL) '
                    'AND (ta.matrix = %s OR ta.matrix IS NULL)',
                (nl[0], nl[1], nl[2], nl[3]))
            template = cursor.fetchone()
            if not template:
                continue
            if template[0] not in templates:
                templates[template[0]] = set()
            templates[template[0]].add(nl[5])
            if nl[4]:
                result['urgent'][template[0]] = True
        for t_id, fractions in templates.items():
            result['pending_fractions'][t_id] = len(fractions)
        return result

    @classmethod
    def search_urgent(cls, name, clause):
        context = Transaction().context
        cursor = Transaction().connection.cursor()
        pool = Pool()
        PlanificationServiceDetail = pool.get(
            'lims.planification.service_detail')
        PlanificationDetail = pool.get('lims.planification.detail')
        Planification = pool.get('lims.planification')
        NotebookLine = pool.get('lims.notebook.line')
        Notebook = pool.get('lims.notebook')
        Fraction = pool.get('lims.fraction')
        Sample = pool.get('lims.sample')
        EntryDetailAnalysis = pool.get('lims.entry.detail.analysis')
        Analysis = pool.get('lims.analysis')
        Template = pool.get('lims.template.analysis_sheet')
        TemplateAnalysis = pool.get('lims.template.analysis_sheet.analysis')

        date_from = context.get('date_from') or str(date.min)
        date_to = context.get('date_to') or str(date.max)
        if not (date_from and date_to):
            return [('id', '=', -1)]

        cursor.execute('SELECT nl.id '
            'FROM "' + NotebookLine._table + '" nl '
                'INNER JOIN "' + PlanificationServiceDetail._table +
                '" psd ON psd.notebook_line = nl.id '
                'INNER JOIN "' + PlanificationDetail._table + '" pd '
                'ON psd.detail = pd.id '
                'INNER JOIN "' + Planification._table + '" p '
                'ON pd.planification = p.id '
            'WHERE p.state = \'preplanned\'')
        planned_lines = [x[0] for x in cursor.fetchall()]
        planned_lines_ids = ', '.join(str(x) for x in [0] + planned_lines)
        preplanned_where = 'AND nl.id NOT IN (%s) ' % planned_lines_ids

        dates_where = ''
        dates_where += ('AND ad.confirmation_date::date >= \'%s\'::date ' %
            date_from)
        dates_where += ('AND ad.confirmation_date::date <= \'%s\'::date ' %
            date_to)

        sql_select = 'SELECT nl.analysis, nl.method, s.product_type, s.matrix '
        sql_from = (
            'FROM "' + NotebookLine._table + '" nl '
            'INNER JOIN "' + Analysis._table + '" nla '
            'ON nla.id = nl.analysis '
            'INNER JOIN "' + Notebook._table + '" n '
            'ON n.id = nl.notebook '
            'INNER JOIN "' + Fraction._table + '" f '
            'ON f.id = n.fraction '
            'INNER JOIN "' + Sample._table + '" s '
            'ON s.id = f.sample '
            'INNER JOIN "' + EntryDetailAnalysis._table + '" ad '
            'ON ad.id = nl.analysis_detail ')
        sql_where = (
            'WHERE nl.urgent = TRUE '
            'AND ad.plannable = TRUE '
            'AND nl.start_date IS NULL '
            'AND nl.annulled = FALSE '
            'AND nla.behavior != \'internal_relation\' ' +
            preplanned_where + dates_where)
        params = []

        if context.get('laboratory'):
            sql_where += 'AND nl.laboratory = %s '
            params.append(context.get('laboratory'))
        if context.get('department'):
            sql_where += 'AND nl.department = %s '
            params.append(context.get('department'))

        field, op, operand = clause
        with Transaction().set_user(0):
            cursor.execute(sql_select + sql_from + sql_where, tuple(params))
        urgent_lines = cursor.fetchall()
        if not urgent_lines:
            if (op, operand) in (('=', True), ('!=', False)):
                return [('id', '=', -1)]
            return []

        urgent_templates = []
        for nl in urgent_lines:
            cursor.execute('SELECT t.id '
                'FROM "' + Template._table + '" t '
                    'INNER JOIN "' + TemplateAnalysis._table + '" ta '
                    'ON t.id = ta.template '
                'WHERE t.active IS TRUE '
                    'AND ta.analysis = %s '
                    'AND (ta.method = %s OR ta.method IS NULL) '
                    'AND (ta.product_type = %s OR ta.product_type IS NULL) '
                    'AND (ta.matrix = %s OR ta.matrix IS NULL)',
                (nl[0], nl[1], nl[2], nl[3]))
            template = cursor.fetchone()
            if not template:
                continue
            urgent_templates.append(template[0])

        if (op, operand) in (('=', True), ('!=', False)):
            return [('id', 'in', urgent_templates)]
        return [('id', 'not in', urgent_templates)]


class TemplateAnalysisSheetAnalysis(ModelSQL, ModelView):
    'Template Analysis'
    __name__ = 'lims.template.analysis_sheet.analysis'

    template = fields.Many2One('lims.template.analysis_sheet', 'Template',
        required=True, ondelete='CASCADE', select=True)
    analysis = fields.Many2One('lims.analysis', 'Analysis',
        required=True, select=True, domain=[('type', '=', 'analysis')])
    method = fields.Many2One('lims.lab.method', 'Method',
        domain=[('id', 'in', Eval('method_domain'))],
        depends=['method_domain'])
    method_domain = fields.Function(fields.Many2Many('lims.lab.method',
        None, None, 'Method domain'),
        'on_change_with_method_domain')
    product_type = fields.Many2One('lims.product.type', 'Product type')
    matrix = fields.Many2One('lims.matrix', 'Matrix')
    expressions = fields.One2Many(
        'lims.template.analysis_sheet.analysis.expression',
        'analysis', 'Special formulas')
    interface = fields.Function(fields.Many2One(
        'lims.interface', 'Device Interface'), 'get_interface',
        searcher='search_interface')

    @fields.depends('analysis', '_parent_analysis.methods')
    def on_change_with_method_domain(self, name=None):
        methods = []
        if self.analysis and self.analysis.methods:
            methods = [m.id for m in self.analysis.methods]
        return methods

    def get_interface(self, name):
        return self.template.interface.id

    @classmethod
    def search_interface(cls, name, clause):
        return [('template.interface',) + tuple(clause[1:])]

    @classmethod
    def validate(cls, template_analysis):
        super().validate(template_analysis)
        for ta in template_analysis:
            ta.check_duplicated()

    def check_duplicated(self):
        clause = [
            ('id', '!=', self.id),
            ('analysis', '=', self.analysis.id),
            ('template.active', '=', True),
            ]
        if self.method:
            clause.append(('method', '=', self.method.id))
        else:
            clause.append(('method', '=', None))
        if self.product_type:
            clause.append(('product_type', '=', self.product_type.id))
        else:
            clause.append(('product_type', '=', None))
        if self.matrix:
            clause.append(('matrix', '=', self.matrix.id))
        else:
            clause.append(('matrix', '=', None))
        duplicated = self.search(clause)
        if duplicated:
            raise UserError(gettext(
                'lims_analysis_sheet.msg_template_analysis_unique',
                analysis=self.analysis.rec_name))


class TemplateAnalysisSheetAnalysisExpression(ModelSQL, ModelView):
    'Special Formula'
    __name__ = 'lims.template.analysis_sheet.analysis.expression'

    analysis = fields.Many2One('lims.template.analysis_sheet.analysis',
        'Analysis', required=True, ondelete='CASCADE', select=True)
    column = fields.Many2One('lims.interface.column', 'Column',
        domain=['OR', ('id', '=', Eval('column')),
            ('interface', '=', Eval('context', {}).get('interface_id'))],
        required=True)
    expression = fields.Char('Formula')
    default_value = fields.Char('Default value')

    @fields.depends('column')
    def on_change_with_expression(self, name=None):
        if self.column:
            return self.column.expression

    @classmethod
    def validate(cls, expressions):
        super().validate(expressions)
        seen_default = {}
        for expr in expressions:
            expr.check_column_matches_template_interface()
            expr.check_template_literal_default_value()
            if expr.default_value and str(expr.default_value).strip():
                key = (expr.analysis.id, expr.column.id)
                if key in seen_default:
                    raise UserError(gettext(
                        'lims_analysis_sheet.msg_expression_duplicate_default',
                        column=expr.column.rec_name))
                seen_default[key] = expr
        for expr in expressions:
            expr.check_duplicate_default_for_column()

    def check_column_matches_template_interface(self):
        if not self.column or not self.analysis:
            return
        if self.column.interface != self.analysis.template.interface:
            raise UserError(gettext(
                'lims_analysis_sheet.msg_expression_column_interface',
                column=self.column.rec_name,
                template=self.analysis.template.rec_name))

    def check_template_literal_default_value(self):
        if not self.default_value or self.default_value.startswith('='):
            return
        col = self.column
        name = col.name
        if col.type_ in [
                'datetime', 'time', 'timestamp', 'timedelta',
                'icon', 'image', 'binary', 'reference',
                ]:
            raise UserError(gettext(
                'lims_interface.invalid_default_value_type',
                name=name))
        if col.type_ == 'boolean':
            try:
                int(self.default_value)
            except Exception:
                raise UserError(gettext(
                    'lims_interface.invalid_default_value_boolean',
                    name=name))
        elif col.type_ == 'date':
            try:
                str2date(self.default_value, col.interface.language)
            except Exception:
                raise UserError(gettext(
                    'lims_interface.invalid_default_value_date',
                    name=name))
        elif col.type_ == 'many2one':
            get_model_resource(
                col.related_model.model, self.default_value, name)
        else:
            ftype = FIELD_TYPE_PYTHON[col.type_]
            try:
                ftype(self.default_value)
            except Exception:
                raise UserError(gettext(
                    'lims_interface.invalid_default_value',
                    value=self.default_value, name=name))

    def check_duplicate_default_for_column(self):
        if not self.default_value or not str(self.default_value).strip():
            return
        domain = [
            ('analysis', '=', self.analysis.id),
            ('column', '=', self.column.id),
            ]
        if self.id:
            domain.append(('id', '!=', self.id))
        others = self.search(domain)
        for other in others:
            if other.default_value and str(other.default_value).strip():
                raise UserError(gettext(
                    'lims_analysis_sheet.msg_expression_duplicate_default',
                    column=self.column.rec_name))


def set_state_info(kind):
    def decorator(func):
        @functools.wraps(func)
        def wrapper(cls, sheets, *args, **kwargs):
            pool = Pool()
            LaboratoryProfessional = pool.get('lims.laboratory.professional')

            result = func(cls, sheets, *args, **kwargs)
            professional_id = LaboratoryProfessional.get_lab_professional()
            if professional_id:
                cls.write(sheets, {
                    '%s_by' % kind: professional_id,
                    '%s_date' % kind: datetime.now(),
                    })
            return result
        return wrapper
    return decorator


class AnalysisSheet(Workflow, ModelSQL, ModelView):
    'Analysis Sheet'
    __name__ = 'lims.analysis_sheet'
    _rec_name = 'number'

    template = fields.Many2One('lims.template.analysis_sheet', 'Template',
        required=True, readonly=True)
    compilation = fields.Many2One('lims.interface.compilation', 'Compilation',
        required=True, readonly=True)
    laboratory = fields.Many2One('lims.laboratory', 'Laboratory',
        readonly=True)
    professional = fields.Many2One('lims.laboratory.professional',
        'Professional', required=True, readonly=True)
    urgent = fields.Function(fields.Boolean('Urgent'), 'get_fields')
    samples_qty = fields.Function(fields.Integer('Samples Qty.'),
        'get_fields')
    number = fields.Char('Number', readonly=True)
    date = fields.Function(fields.DateTime('Date'), 'get_date',
        searcher='search_date')
    date2 = fields.Function(fields.Date('Date'), 'get_date2',
        searcher='search_date2')
    state = fields.Selection([
        ('draft', 'Draft'),
        ('active', 'Active'),
        ('validated', 'Validated'),
        ('done', 'Done'),
        ('annulled', 'Annulled'),
        ], 'State', required=True, readonly=True)
    planification = fields.Many2One('lims.planification', 'Planification',
        readonly=True)
    planning_date = fields.Function(fields.Date('Planning Date'),
        'get_planning_date', searcher='search_planning_date')
    partial_analysys = fields.Function(fields.Boolean('Partial analysis'),
        'get_fields')
    completion_percentage = fields.Function(fields.Numeric('Complete',
        digits=(1, 4), domain=[
            ('completion_percentage', '>=', 0),
            ('completion_percentage', '<=', 1),
            ]),
        'get_fields')
    report_cache = fields.Binary('Report', readonly=True,
        file_id='report_cache_id', store_prefix='analysis_sheet')
    report_cache_id = fields.Char('Report ID', readonly=True)
    report_format = fields.Char('Report Format', readonly=True)
    activated_by = fields.Many2One('lims.laboratory.professional',
        'Activated By', readonly=True)
    activated_date = fields.DateTime('Activated Date', readonly=True)
    validated_by = fields.Many2One('lims.laboratory.professional',
        'Validated By', readonly=True)
    validated_date = fields.DateTime('Validated Date', readonly=True)
    confirmed_by = fields.Many2One('lims.laboratory.professional',
        'Confirmed By', readonly=True)
    confirmed_date = fields.DateTime('Confirmed Date', readonly=True)
    annulled_by = fields.Many2One('lims.laboratory.professional',
        'Annulled By', readonly=True)
    annulled_date = fields.DateTime('Annulled Date', readonly=True)
    view = fields.Many2One('lims.interface.view', 'View',
        domain=[('interface', '=', Eval('interface'))],
        states={'invisible': Eval('state') == 'draft'},
        depends=['state', 'interface'])
    interface = fields.Function(fields.Many2One('lims.interface', 'Interface'),
        'get_interface')
    related_samples = fields.Many2Many('lims.analysis_sheet-lims.sample',
        'sheet', 'sample', 'Samples', readonly=True)
    samples = fields.Char('Samples', readonly=True)
    out_of_ranges = fields.Function(fields.Boolean('Out of Ranges'), 'get_out_of_ranges')

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._order.insert(0, ('date', 'DESC'))
        t = cls.__table__()
        cls._sql_constraints += [
            ('compilation_uniq', Unique(t, t.compilation),
                'lims_analysis_sheet.msg_sheet_compilation_unique'),
            ]
        cls._transitions |= set((
            ('draft', 'active'),
            ('draft', 'annulled'),
            ('active', 'validated'),
            ('active', 'annulled'),
            ('validated', 'active'),
            ('validated', 'done'),
            ('validated', 'annulled'),
            ))
        cls._buttons.update({
            'activate': {
                'invisible': ~Eval('state').in_(['draft', 'validated']),
                'icon': If(Eval('state') == 'draft', 'tryton-forward',
                    'tryton-back'),
                'depends': ['state'],
                },
            'view_data': {
                'invisible': Eval('state') == 'draft',
                'depends': ['state'],
                },
            'view_grouped_data': {
                'invisible': Eval('state') == 'draft',
                'depends': ['state'],
                },
            'validate_': {
                'invisible': Eval('state') != 'active',
                'icon': 'tryton-forward',
                'depends': ['state'],
                },
            'confirm': {
                'invisible': Eval('state') != 'validated',
                'icon': 'tryton-ok',
                'depends': ['state'],
                },
            'annul': {
                'invisible': ~Eval('state').in_(
                    ['draft', 'active', 'validated']),
                'icon': 'tryton-cancel',
                'depends': ['state'],
                },
            })

    @staticmethod
    def default_state():
        return 'draft'

    def get_date(self, name):
        return self.compilation.date_time

    @classmethod
    def search_date(cls, name, clause):
        return [('compilation.date_time',) + tuple(clause[1:])]

    @classmethod
    def order_date(cls, tables):
        Compilation = Pool().get('lims.interface.compilation')
        field = Compilation._fields['date_time']
        table, _ = tables[None]
        compilation_tables = tables.get('compilation')
        if compilation_tables is None:
            compilation = Compilation.__table__()
            compilation_tables = {
                None: (compilation, compilation.id == table.compilation),
                }
            tables['compilation'] = compilation_tables
        return field.convert_order('date_time', compilation_tables,
            Compilation)

    def get_planning_date(self, name):
        return self.planification and self.planification.date or None

    @classmethod
    def search_planning_date(cls, name, clause):
        return [('planification.date',) + tuple(clause[1:])]

    def get_date2(self, name):
        pool = Pool()
        Company = pool.get('company.company')

        date = self.compilation.date_time
        if not date:
            return None
        company_id = Transaction().context.get('company')
        if company_id:
            date = Company(company_id).convert_timezone_datetime(date)
        return date.date()

    @classmethod
    def search_date2(cls, name, clause):
        pool = Pool()
        Company = pool.get('company.company')
        Compilation = pool.get('lims.interface.compilation')
        cursor = Transaction().connection.cursor()

        timezone = None
        company_id = Transaction().context.get('company')
        if company_id:
            timezone = Company(company_id).timezone
        timezone_datetime = 'c.date_time::timestamp AT TIME ZONE \'UTC\''
        if timezone:
            timezone_datetime += ' AT TIME ZONE \'' + timezone + '\''

        operator_ = clause[1:2][0]
        cursor.execute('SELECT s.id '
                'FROM "' + cls._table + '" s '
                    'INNER JOIN "' + Compilation._table + '" c '
                    'ON s.compilation = c.id '
                'WHERE (' + timezone_datetime + ')::date ' +
                operator_ + ' %s::date', clause[2:3])
        return [('id', 'in', [x[0] for x in cursor.fetchall()])]

    order_date2 = order_date

    @classmethod
    def get_fields(cls, sheets, names):
        cursor = Transaction().connection.cursor()
        pool = Pool()
        ModelData = pool.get('ir.model.data')
        Field = pool.get('lims.interface.table.field')
        notebook_line = pool.get('lims.notebook.line').__table__()

        _ZERO = Decimal(0)
        digits = cls.completion_percentage.digits[1]
        result_modifiers = [
            ModelData.get_id('lims', 'result_modifier_d'),
            ModelData.get_id('lims', 'result_modifier_nd'),
            ModelData.get_id('lims', 'result_modifier_pos'),
            ModelData.get_id('lims', 'result_modifier_neg'),
            ModelData.get_id('lims', 'result_modifier_ni'),
            ModelData.get_id('lims', 'result_modifier_abs'),
            ModelData.get_id('lims', 'result_modifier_pre')]

        result = {
            'urgent': {},
            'samples_qty': {},
            'partial_analysys': {},
            'completion_percentage': {},
            }
        for s in sheets:
            sql_table = Table(s.compilation.table.name)
            sql_join = sql_table.join(notebook_line,
                condition=sql_table.notebook_line == notebook_line.id)

            cursor.execute(*sql_table.select(Count(Literal('*')),
                where=((sql_table.compilation == s.compilation.id) &
                    (sql_table.notebook_line != Null))))
            total = cursor.fetchone()[0]

            results = _ZERO
            if s.state != 'draft':
                table_id = s.compilation.table.id

                result_field = None
                result_column = Field.search([
                    ('table', '=', table_id),
                    ('transfer_field', '=', True),
                    ('related_line_field.name', '=', 'result'),
                    ])
                if result_column:
                    result_field = result_column[0].name
                    result_field_type = result_column[0].type

                literal_result_column = Field.search([
                    ('table', '=', table_id),
                    ('transfer_field', '=', True),
                    ('related_line_field.name', '=', 'literal_result'),
                    ])
                literal_result_field = (literal_result_column and
                    literal_result_column[0].name or None)

                result_modifier_column = Field.search([
                    ('table', '=', table_id),
                    ('transfer_field', '=', True),
                    ('related_line_field.name', '=', 'result_modifier'),
                    ])
                result_modifier_field = (result_modifier_column and
                    result_modifier_column[0].name or None)

                result_clause = Literal(False)
                if result_field:
                    if result_field_type == 'char':
                        result_clause |= (Coalesce(Column(sql_table,
                            result_field), '') != '')
                    else:
                        result_clause |= (Column(sql_table,
                            result_field) != Null)
                if literal_result_field:
                    result_clause |= (Coalesce(Column(sql_table,
                        literal_result_field), '') != '')
                if result_modifier_field:
                    result_clause |= (Column(sql_table,
                        result_modifier_field).in_(result_modifiers))

                cursor.execute(*sql_join.select(Count(Literal('*')),
                    where=(sql_table.compilation == s.compilation.id) & (
                        (notebook_line.end_date != Null) |
                        (sql_table.annulled == Literal(True)) |
                        result_clause)))
                results = cursor.fetchone()[0]

            result['urgent'][s.id] = False
            cursor.execute(*sql_join.select(Count(Literal('*')),
                where=(sql_table.compilation == s.compilation.id) &
                    (notebook_line.urgent == Literal(True))))
            if cursor.fetchone()[0] > 0:
                result['urgent'][s.id] = True

            samples = {}
            cursor.execute(*sql_join.select(notebook_line.notebook,
                notebook_line.analysis,
                where=sql_table.compilation == s.compilation.id))
            for x in cursor.fetchall():
                if x[0] not in samples:
                    samples[x[0]] = []
                samples[x[0]].append(x[1])
            result['samples_qty'][s.id] = len(samples)

            result['partial_analysys'][s.id] = False
            template_analysis = [ta.analysis.id
                for ta in s.template.analysis]
            for k, v in samples.items():
                if not all(x in v for x in template_analysis):
                    result['partial_analysys'][s.id] = True
                    break

            result['completion_percentage'][s.id] = _ZERO
            if total and results:
                result['completion_percentage'][s.id] = Decimal(
                    results / Decimal(total)
                    ).quantize(Decimal(str(10 ** -digits)))

        return result

    def get_interface(self, name):
        return self.compilation.interface.id

    def get_out_of_ranges(self, name):
        # TODO: improve perf
        res = False
        Column = Pool().get('lims.interface.column')
        Data = Pool().get('lims.interface.data')
        validation_column = Column.search([
                                        ('interface','=',self.interface),
                                        ('validation_column','=',True)
                                        ])
        if not len(validation_column):
            return False
        validation_column = validation_column[0].alias
        with Transaction().set_context(
                    lims_interface_table=self.compilation.table.id):
                clause = [('compilation', '=', self.compilation.id)]
                lines = Data.search(clause)
                for line in lines:
                    try:
                        if getattr(line, validation_column):
                            res = True
                            break
                    except AttributeError:
                        pass
                    
        return res

    @classmethod
    def get_notebook_lines(cls, records):
        pool = Pool()
        Data = pool.get('lims.interface.data')
        notebook_lines = []
        for record in records:
            with Transaction().set_context(
                        lims_interface_table=record.compilation.table.id):
                    lines = Data.search([('compilation', '=', record.compilation.id)])
                    notebook_lines += filter(None, [line.notebook_line for line in lines])

        return notebook_lines

    @classmethod
    def create(cls, vlist):
        vlist = cls.set_number(vlist)
        sheets = super().create(vlist)
        cls.update_compilation(sheets)
        return sheets

    @classmethod
    def set_number(cls, vlist):
        pool = Pool()
        Config = pool.get('lims.configuration')

        config = Config(1)
        if not config.analysis_sheet_sequence:
            return vlist

        vlist = [x.copy() for x in vlist]
        for values in vlist:
            number = config.analysis_sheet_sequence.get()
            values['number'] = number
        return vlist

    @classmethod
    def update_compilation(cls, sheets):
        Compilation = Pool().get('lims.interface.compilation')
        to_save = []
        for s in sheets:
            compilation = Compilation(s.compilation.id)
            compilation.analysis_sheet = s.id
            to_save.append(compilation)
        Compilation.save(to_save)

    @classmethod
    def delete(cls, sheets):
        Compilation = Pool().get('lims.interface.compilation')
        for s in sheets:
            if s.state == 'done':
                raise UserError(gettext(
                    'lims_analysis_sheet.delete_done_sheet'))
        compilations = [s.compilation for s in sheets]
        super().delete(sheets)
        Compilation.delete(compilations)

    @classmethod
    @ModelView.button
    @Workflow.transition('active')
    @set_state_info('activated')
    def activate(cls, sheets):
        pool = Pool()
        Data = pool.get('lims.interface.data')
        NotebookLine = pool.get('lims.notebook.line')
        Compilation = pool.get('lims.interface.compilation')

        for s in sheets:
            t_analysis_ids = [ta.analysis.id for ta in s.template.analysis]

            notebooks_ids = []
            with Transaction().set_context(
                    lims_interface_table=s.compilation.table.id):
                lines = Data.search([('compilation', '=', s.compilation.id)])
                for line in lines:
                    nb_line = line.notebook_line
                    if nb_line:
                        notebooks_ids.append(nb_line.notebook.id)
            if notebooks_ids:
                clause = [
                    ('notebook', 'in', notebooks_ids),
                    ('analysis', 'in', t_analysis_ids),
                    ('analysis.behavior', '=', 'internal_relation'),
                    ('result', 'in', (None, '')),
                    ('end_date', '=', None),
                    ('annulment_date', '=', None),
                    ]
                notebook_lines = NotebookLine.search(clause)
                if notebook_lines:
                    s.create_lines(notebook_lines)

        Compilation.activate([s.compilation for s in sheets])

    @classmethod
    @ModelView.button_action(
        'lims_analysis_sheet.wiz_analysis_sheet_open_data')
    def view_data(cls, sheets):
        pass

    @classmethod
    @ModelView.button_action(
        'lims_analysis_sheet.wiz_analysis_sheet_edit_multi_sample_data')
    def view_grouped_data(cls, sheets):
        pass

    @classmethod
    @ModelView.button
    @Workflow.transition('validated')
    @set_state_info('validated')
    def validate_(cls, sheets):
        Compilation = Pool().get('lims.interface.compilation')
        cls.check_results(sheets)
        cls.check_controls(sheets)
        Compilation.validate_([s.compilation for s in sheets])

    @classmethod
    @ModelView.button
    @Workflow.transition('done')
    @set_state_info('confirmed')
    def confirm(cls, sheets):
        Compilation = Pool().get('lims.interface.compilation')
        cls.exec_sheet_wizards(sheets)
        cls.check_results(sheets)
        #cls.check_controls(sheets)  # already done in validate_()
        with Transaction().set_context(avoid_accept_result=True):
            Compilation.confirm([s.compilation for s in sheets])
            cls.exec_notebook_wizards(sheets)
            cls.confirm_compilations(sheets)

    @classmethod
    def check_results(cls, sheets):
        pool = Pool()
        Field = pool.get('lims.interface.table.field')
        Data = pool.get('lims.interface.data')
        Compilation = pool.get('lims.interface.compilation')

        for s in sheets:
            table_id = s.compilation.table.id

            result_column = Field.search([
                ('table', '=', table_id),
                ('transfer_field', '=', True),
                ('related_line_field.name', '=', 'result'),
                ])
            result_field = (result_column and
                result_column[0].name or None)

            literal_result_column = Field.search([
                ('table', '=', table_id),
                ('transfer_field', '=', True),
                ('related_line_field.name', '=', 'literal_result'),
                ])
            literal_result_field = (literal_result_column and
                literal_result_column[0].name or None)

            result_modifier_column = Field.search([
                ('table', '=', table_id),
                ('transfer_field', '=', True),
                ('related_line_field.name', '=', 'result_modifier'),
                ])
            result_modifier_field = (result_modifier_column and
                result_modifier_column[0].name or None)

            if (not result_column and not literal_result_column and
                    not result_modifier_column):
                raise UserError(gettext(
                    'lims_analysis_sheet.msg_template_not_result_field'))

            with Transaction().set_context(lims_interface_table=table_id):
                lines = Data.search([('compilation', '=', s.compilation.id)])
                if not lines:
                    raise UserError(gettext(
                        'lims_analysis_sheet.msg_sheet_not_lines'))
                for line in lines:
                    if not Compilation._allow_confirm_line(line):
                        continue
                    if line.annulled:
                        continue
                    if (result_field and getattr(line,
                            result_field) not in (None, '')):
                        continue
                    if (literal_result_field and getattr(line,
                            literal_result_field) not in (None, '')):
                        continue
                    if (result_modifier_field and getattr(line,
                            result_modifier_field) and getattr(line,
                            result_modifier_field).code in (
                            'd', 'nd', 'pos', 'neg', 'ni', 'abs', 'pre')):
                        continue
                    raise UserError(gettext(
                            'lims_analysis_sheet.msg_sheet_not_results'))

    @classmethod
    def check_controls(cls, sheets):
        pool = Pool()
        Data = pool.get('lims.interface.data')
        Compilation = pool.get('lims.interface.compilation')

        for s in sheets:
            if not s.template.controls_required:
                continue
            controls_allowed = s.template.controls_allowed

            with Transaction().set_context(
                    lims_interface_table=s.compilation.table.id):
                ok = False
                lines = Data.search([('compilation', '=', s.compilation.id)])
                for line in lines:
                    if not Compilation._allow_confirm_line(line):
                        continue
                    nb_line = line.notebook_line
                    if nb_line.fraction.special_type in controls_allowed:
                        ok = True
                        break
                if not ok:
                    raise UserError(gettext(
                        'lims_analysis_sheet.msg_sheet_not_controls'))

    @classmethod
    def exec_sheet_wizards(cls, sheets):
        pool = Pool()
        EvaluateRules = pool.get('lims.analysis_sheet.evaluate_rules',
            type='wizard')
        LimitsValidation = pool.get('lims.analysis_sheet.limits_validation',
            type='wizard')

        for s in sheets:
            # Evaluate Sheet Rules
            session_id, _, _ = EvaluateRules.create()
            evaluate_rules = EvaluateRules(session_id)
            with Transaction().set_context(lims_analysis_sheet=s.id):
                evaluate_rules.transition_evaluate()

            # Validate Limits
            session_id, _, _ = LimitsValidation.create()
            limits_validation = LimitsValidation(session_id)
            with Transaction().set_context(lims_analysis_sheet=s.id,
                    unattended=True):
                limits_validation.transition_validate_limits()

        return

    @classmethod
    def exec_notebook_wizards(cls, sheets):
        pool = Pool()
        Data = pool.get('lims.interface.data')
        NotebookLine = pool.get('lims.notebook.line')
        EvaluateRules = pool.get('lims.notebook.evaluate_rules',
            type='wizard')
        CalculateInternalRelations = pool.get(
            'lims.notebook.calculate_internal_relations',
            type='wizard')
        CalculateInternalRelations1 = pool.get(
            'lims.notebook.internal_relations_calc_1',
            type='wizard')
        LimitsValidation = pool.get('lims.notebook.limits_validation',
            type='wizard')

        for s in sheets:
            notebook_ids = []
            with Transaction().set_context(
                    lims_interface_table=s.compilation.table.id):
                lines = Data.search([('compilation', '=', s.compilation.id)])
                for line in lines:
                    if line.notebook_line:
                        notebook_ids.append(line.notebook_line.notebook.id)

            for i in range(2):
                # Evaluate Notebook Rules
                session_id, _, _ = EvaluateRules.create()
                evaluate_rules = EvaluateRules(session_id)
                for notebook_id in list(set(notebook_ids)):
                    with Transaction().set_context(_check_access=True):
                        notebook_lines = NotebookLine.search([
                            ('notebook', '=', notebook_id),
                            ])
                    evaluate_rules.evaluate_rules(notebook_lines)

                # Calculate Internal Relations
                session_id, _, _ = CalculateInternalRelations.create()
                calculate_ir = CalculateInternalRelations(session_id)
                with Transaction().set_context(_check_access=True,
                        active_ids=list(set(notebook_ids))):
                    calculate_ir.transition_calcuate()

                session_id, _, _ = CalculateInternalRelations1.create()
                calculate_ir = CalculateInternalRelations1(session_id)
                for notebook_id in list(set(notebook_ids)):
                    with Transaction().set_context(_check_access=True):
                        notebook_lines = NotebookLine.search([
                            ('notebook', '=', notebook_id),
                            ])
                    if calculate_ir.get_relations(notebook_lines):
                        calculate_ir.transition_confirm()

            # Validate Limits
            session_id, _, _ = LimitsValidation.create()
            limits_validation = LimitsValidation(session_id)
            for notebook_id in list(set(notebook_ids)):
                with Transaction().set_context(_check_access=True):
                    notebook_lines = NotebookLine.search([
                        ('notebook', '=', notebook_id),
                        ])
                limits_validation.lines_limits_validation(notebook_lines)

        return

    @classmethod
    def confirm_compilations(cls, sheets):
        pool = Pool()
        Data = pool.get('lims.interface.data')
        NotebookLine = pool.get('lims.notebook.line')
        Compilation = pool.get('lims.interface.compilation')
        Date = pool.get('ir.date')
        Sample = pool.get('lims.sample')
        Attachment = pool.get('ir.attachment')

        avoid_accept_result = Transaction().context.get('avoid_accept_result',
            False)

        now = datetime.now()
        today = Date.today()

        for s in sheets:
            sample_ids = set()
            with Transaction().set_context(
                    lims_interface_table=s.compilation.table.id):
                lines = Data.search([('compilation', '=', s.compilation.id)])
                for line in lines:
                    if not Compilation._allow_confirm_line(line):
                        continue
                    nb_line = line.notebook_line
                    data = {
                        'end_date': today,
                        'analysis_sheet': s.id,
                        }
                    # Relate compilation line attachments to notebook line
                    attachments = Attachment.search([
                        ('resource', '=', 'lims.interface.data,%s' % line.id)
                    ])
                    if attachments:
                        data['sheet_attachments'] = [('add',
                        [a.id for a in attachments])]
                    # if the analysis was scheduled for a future date
                    if not nb_line.start_date or nb_line.start_date > today:
                        data['start_date'] = today
                    # if already avoided in compilations then accept here
                    if not line.annulled and (avoid_accept_result and
                            nb_line.laboratory.automatic_accept_result):
                        #data['end_date'] = today
                        data['accepted'] = True
                        data['acceptance_date'] = now
                    with Transaction().set_context(update_samples_state=False):
                        NotebookLine.write([nb_line], data)
                    sample_ids.add(nb_line.sample.id)
            Sample.update_samples_state(list(sample_ids))

    @classmethod
    @ModelView.button
    @Workflow.transition('annulled')
    @set_state_info('annulled')
    def annul(cls, sheets):
        pool = Pool()
        Config = pool.get('lims.configuration')
        Data = pool.get('lims.interface.data')
        NotebookLine = pool.get('lims.notebook.line')
        ModelData = pool.get('ir.model.data')

        config_ = Config(1)
        annul_notebook_lines = config_.analysis_sheet_annul_notebook_lines
        to_write = list()
        for s in sheets:
            with Transaction().set_context(
                    lims_interface_table=s.compilation.table.id):
                lines = Data.search([
                    ('compilation', '=', s.compilation.id)])
                if not lines:
                    continue
                for line in lines:
                    nb_line = line.notebook_line
                    if not nb_line:
                        continue
                    if nb_line.annulled:
                        continue
                    if annul_notebook_lines:
                        to_write.append(nb_line)
                    else:
                        raise UserError(gettext(
                            'lims_interface.msg_line_not_annulled',
                            notebook_line=nb_line.rec_name))
        if to_write:
            now = datetime.now()
            result_modifier_na = ModelData.get_id('lims', 'result_modifier_na')
            NotebookLine.write(to_write, {
                'result_modifier': result_modifier_na,
                'annulled': True,
                'annulment_date': now,
                'report': False,
                })

    @classmethod
    def annul_sheets_without_pending_lines(cls, notebook_lines):
        '''
        Annul the draft and active sheets of the given notebook lines
        where all the lines are annulled
        '''
        pool = Pool()
        Config = pool.get('lims.configuration')
        Data = pool.get('lims.interface.data')

        if not Config(1).analysis_sheet_auto_annul:
            return

        keys = set()
        for nb_line in notebook_lines:
            template_id = nb_line.get_analysis_sheet_template()
            if template_id:
                keys.add((template_id, nb_line.fraction.sample.number))
        sheets = set()
        for template_id, sample_number in keys:
            sheets.update(cls.search([
                ('template', '=', template_id),
                ('state', 'in', ['draft', 'active']),
                ('samples', 'ilike', '%%%s%%' % sample_number),
                ]))

        to_annul = []
        for sheet in sheets:
            with Transaction().set_context(
                    lims_interface_table=sheet.compilation.table.id):
                domain = [
                    ('compilation', '=', sheet.compilation.id),
                    ('notebook_line', '!=', None),
                    ]
                if Data.search(domain + [
                        ('notebook_line.annulled', '=', False),
                        ], count=True):
                    continue
                if Data.search(domain, count=True):
                    to_annul.append(sheet)
        if to_annul:
            cls.annul(to_annul)

    def get_new_compilation(self, defaults={}):
        Compilation = Pool().get('lims.interface.compilation')
        self.template.check_interface_ready()
        compilation = Compilation(
            table=self.template.interface.table.id,
            interface=self.template.interface.id,
            revision=self.template.interface.revision,
            )
        for field, value in defaults.items():
            setattr(compilation, field, value)
        return compilation

    def _find_annulled_interface_line(self, nl):
        pool = Pool()
        NbLine = pool.get('lims.notebook.line')
        Data = pool.get('lims.interface.data')

        annulled_nls = NbLine.search([
            ('notebook', '=', nl.notebook.id),
            ('analysis', '=', nl.analysis.id),
            ('annulled', '=', True),
            ])
        if not annulled_nls:
            return None

        rows = Data.search([
            ('compilation', '=', self.compilation.id),
            ('notebook_line', 'in', [x.id for x in annulled_nls]),
            ('annulled', '=', True),
            ], limit=1)
        return rows[0] if rows else None

    def _relink_annulled_interface_line(self, row, nl):
        pool = Pool()
        Field = pool.get('lims.interface.table.field')
        Data = pool.get('lims.interface.data')
        interface = self.template.interface
        table_id = self.compilation.table.id

        vals = {
            'notebook_line': nl.id,
            'annulled': False,
            }
        for col in Field.search([
                ('table', '=', table_id),
                ('transfer_field', '=', True),
                ]):
            vals[col.name] = None

        if interface.fraction_field:
            if interface.fraction_field.type_ == 'many2one':
                vals[interface.fraction_field.alias] = nl.fraction.id
            else:
                vals[interface.fraction_field.alias] = nl.fraction.number
        if interface.analysis_field:
            if interface.analysis_field.type_ == 'many2one':
                vals[interface.analysis_field.alias] = nl.analysis.id
            else:
                vals[interface.analysis_field.alias] = nl.analysis.rec_name
        if interface.method_field:
            if interface.method_field.type_ == 'many2one':
                vals[interface.method_field.alias] = nl.method.id
            else:
                vals[interface.method_field.alias] = nl.method.rec_name
        if interface.repetition_field:
            vals[interface.repetition_field.alias] = nl.repetition

        Data.write([row], vals)

    def create_lines(self, lines, update_samples_list=True):
        Data = Pool().get('lims.interface.data')

        interface = self.template.interface
        schema, _ = self.compilation._get_schema()
        defaults = self.get_data_defaults()
        overrides = self._get_template_default_value_overrides()
        language = self.compilation.interface.language

        with Transaction().set_context(
                lims_interface_table=self.compilation.table.id):
            data = []
            for nl in lines:
                if Data.search([
                        ('compilation', '=', self.compilation.id),
                        ('notebook_line', '=', nl.id),
                        ], limit=1):
                    continue

                annulled_row = self._find_annulled_interface_line(nl)
                if annulled_row:
                    self._relink_annulled_interface_line(annulled_row, nl)
                    continue

                line = {
                    'compilation': self.compilation.id,
                    'notebook_line': nl.id,
                    }
                d = defaults.copy()
                override_for_line = overrides.get(nl.analysis.id, {})
                for alias in override_for_line:
                    if alias not in schema:
                        continue
                    for key in self._schema_keys_to_clear(
                            schema[alias], alias):
                        d.pop(key, None)
                line.update(d)

                for alias, raw in override_for_line.items():
                    if alias not in schema:
                        continue
                    if not raw or not str(raw).strip():
                        continue
                    raw = str(raw).strip()
                    if raw.startswith('='):
                        value = self._resolve_default_formula_with_nl(raw, nl)
                    else:
                        value = self._resolve_literal_schema_default(
                            schema[alias], raw, language)
                    self._apply_default_to_mapping(
                        line, alias, schema[alias], value)

                for k in list(schema.keys()):
                    if k in override_for_line:
                        continue
                    default_value = schema[k]['default_value']
                    if (default_value is None or
                            not default_value.startswith('=')):
                        continue
                    if default_value.startswith('=REFERENCE_VALUE('):
                        continue
                    if default_value.startswith('=VAR('):
                        parser = formulas.Parser()
                        ast = parser.ast(default_value)[1].compile()
                        inputs = [nl]
                        try:
                            value = ast(*inputs)
                        except schedula.utils.exc.DispatcherError:
                            value = None
                        value = self._normalize_formula_value(value)
                    else:
                        path = default_value[1:].split('.')
                        field = path.pop(0)
                        try:
                            value = getattr(nl, field)
                            while path:
                                field = path.pop(0)
                                value = getattr(value, field)
                        except AttributeError:
                            value = None

                    self._apply_default_to_mapping(
                        line, k, schema[k], value)

                if interface.fraction_field:
                    if interface.fraction_field.type_ == 'many2one':
                        line[interface.fraction_field.alias] = nl.fraction.id
                    else:
                        line[interface.fraction_field.alias] = (
                            nl.fraction.number)
                if interface.analysis_field:
                    if interface.analysis_field.type_ == 'many2one':
                        line[interface.analysis_field.alias] = nl.analysis.id
                    else:
                        line[interface.analysis_field.alias] = (
                            nl.analysis.rec_name)
                if interface.method_field:
                    if interface.method_field.type_ == 'many2one':
                        line[interface.method_field.alias] = nl.method.id
                    else:
                        line[interface.method_field.alias] = (
                            nl.method.rec_name)
                if interface.repetition_field:
                    line[interface.repetition_field.alias] = nl.repetition
                data.append(line)

            if data:
                Data.create(data)

        if update_samples_list:
            self._update_samples_list()

    def _update_samples_list(self):
        pool = Pool()
        Notebook = pool.get('lims.notebook')

        notebooks = self.get_notebooks([self])
        samples = list(set([Notebook(id).fraction.sample
            for id in notebooks]))
        self.related_samples = samples
        self.samples = ' - '.join([
            sample.number for sample in samples])
        self.save()
        return samples

    @classmethod
    def cleanup_orphan_interface_rows(cls, sheets):
        pool = Pool()
        Data = pool.get('lims.interface.data')
        NotebookLine = pool.get('lims.notebook.line')
        cursor = Transaction().connection.cursor()
        notebook_line = NotebookLine.__table__()
        for sheet in sheets:
            sql_table = Table(sheet.compilation.table.name)
            sql_join = sql_table.join(notebook_line, 'LEFT',
                condition=sql_table.notebook_line == notebook_line.id)
            cursor.execute(*sql_join.select(sql_table.id,
                where=((sql_table.compilation == sheet.compilation.id)
                    & (sql_table.notebook_line != Null)
                    & (notebook_line.id == Null))))
            orphan_ids = [x[0] for x in cursor.fetchall()]
            if not orphan_ids:
                continue
            with Transaction().set_context(
                    lims_interface_table=sheet.compilation.table.id):
                orphans = Data.browse(orphan_ids)
                if orphans:
                    with Transaction().set_context(clean_start_date=False):
                        Data.delete(orphans)

    @classmethod
    def get_lines_in_other_sheets(cls, sheet, notebook_lines):
        'Notebook lines already loaded in another sheet of the same template'
        pool = Pool()
        Data = pool.get('lims.interface.data')

        if not notebook_lines:
            return set()

        other_sheets = cls.search([
            ('id', '!=', sheet.id),
            ('template', '=', sheet.template.id),
            ('state', '!=', 'annulled'),
            ])
        if not other_sheets:
            return set()

        compilations = {}
        for other_sheet in other_sheets:
            table_id = other_sheet.compilation.table.id
            compilations.setdefault(table_id, []).append(
                other_sheet.compilation.id)

        nl_ids = [nl.id for nl in notebook_lines]
        res = set()
        for table_id, compilation_ids in compilations.items():
            with Transaction().set_context(lims_interface_table=table_id):
                lines = Data.search([
                    ('compilation', 'in', compilation_ids),
                    ('notebook_line', 'in', nl_ids),
                    ])
                for line in lines:
                    if line.annulled or not line.notebook_line:
                        continue
                    res.add(line.notebook_line.id)
        return res

    @classmethod
    def sync_fraction_after_service_change(cls, fraction):
        pool = Pool()
        NotebookLine = pool.get('lims.notebook.line')
        sample = fraction.sample

        sheets = cls.search([
            ('state', 'in', ['draft', 'active', 'validated']),
            ('related_samples', '=', sample.id),
            ])
        if not sheets:
            return

        cls.cleanup_orphan_interface_rows(sheets)

        notebook_lines = NotebookLine.search([
            ('fraction', '=', fraction.id),
            ('annulled', '=', False),
            ('end_date', '=', None),
            ])
        nls_with_template = [nl for nl in notebook_lines
            if nl.get_analysis_sheet_template()]

        # the most recent sheet of each template takes the pending lines,
        # the older ones must not receive them again
        for sheet in sorted(sheets, key=lambda s: s.id, reverse=True):
            nls_for_sheet = [nl for nl in nls_with_template
                if nl.get_analysis_sheet_template() == sheet.template.id]
            if nls_for_sheet:
                in_other_sheets = cls.get_lines_in_other_sheets(
                    sheet, nls_for_sheet)
                nls_for_sheet = [nl for nl in nls_for_sheet
                    if nl.id not in in_other_sheets]
            if nls_for_sheet:
                sheet.create_lines(nls_for_sheet, update_samples_list=False)
            sheet._update_samples_list()

    @classmethod
    def get_notebooks(cls, records):
        cursor = Transaction().connection.cursor()
        pool = Pool()

        notebook_line = pool.get('lims.notebook.line').__table__()
        notebooks = set()
        for sheet in records:
            sql_table = Table(sheet.compilation.table.name)
            sql_join = sql_table.join(notebook_line,
                condition=sql_table.notebook_line == notebook_line.id)
            cursor.execute(*sql_join.select(notebook_line.notebook,
                where=sql_table.compilation == sheet.compilation.id))
            for x in cursor.fetchall():
                notebooks.add(x[0])
        return list(notebooks)

    def _get_template_default_value_overrides(self):
        overrides = {}
        for ta in self.template.analysis:
            aid = ta.analysis.id
            for expr in ta.expressions:
                if expr.default_value is None:
                    continue
                raw = str(expr.default_value).strip()
                if not raw:
                    continue
                if aid not in overrides:
                    overrides[aid] = {}
                overrides[aid][expr.column.alias] = raw
        return overrides

    @staticmethod
    def _schema_keys_to_clear(schema_entry, alias):
        if schema_entry['grouped_repetitions'] is None:
            return [alias]
        reps = (schema_entry['grouped_repetitions'] or 1) + 1
        return ['%s_%s' % (alias, rep) for rep in range(1, reps)]

    @staticmethod
    def _apply_default_to_mapping(mapping, alias, schema_entry, value):
        if schema_entry['grouped_repetitions'] is None:
            mapping[alias] = value
        else:
            reps = (schema_entry['grouped_repetitions'] or 1) + 1
            for rep in range(1, reps):
                mapping['%s_%s' % (alias, rep)] = value

    @staticmethod
    def _normalize_formula_value(value):
        if isinstance(value, list):
            value = str(value)
        elif not isinstance(value, ALLOWED_RESULT_TYPES):
            value = value.tolist()
        if isinstance(value, formulas.tokens.operand.XlError):
            value = None
        elif isinstance(value, list):
            for x in chain(*value):
                if isinstance(x, formulas.tokens.operand.XlError):
                    value = None
        return value

    def _resolve_literal_schema_default(self, schema_entry, raw, language):
        typ = schema_entry['type']
        if typ == 'integer':
            return int(raw)
        if typ == 'float':
            return float(raw)
        if typ == 'numeric':
            return Decimal(str(raw))
        if typ == 'boolean':
            return bool(raw)
        if typ == 'date':
            return str2date(raw, language)
        if typ == 'many2one':
            resource = get_model_resource(
                schema_entry['model_name'], raw,
                schema_entry['field_name'])
            return resource and resource[0].id
        return str(raw)

    def _resolve_default_formula_with_nl(self, raw, nl):
        if raw.startswith('=REFERENCE_VALUE('):
            parser = formulas.Parser()
            ast = parser.ast(raw)[1].compile()
            try:
                value = ast()
            except schedula.utils.exc.DispatcherError as e:
                raise UserError(e.args[0] % e.args[1:])
            return self._normalize_formula_value(value)
        if raw.startswith('=VAR('):
            parser = formulas.Parser()
            ast = parser.ast(raw)[1].compile()
            inputs = [nl]
            try:
                value = ast(*inputs)
            except schedula.utils.exc.DispatcherError:
                value = None
            return self._normalize_formula_value(value)
        path = raw[1:].split('.')
        field = path.pop(0)
        try:
            value = getattr(nl, field)
            while path:
                field = path.pop(0)
                value = getattr(value, field)
        except AttributeError:
            value = None
        return value

    def get_data_defaults(self):
        defaults = {}
        schema, _ = self.compilation._get_schema()
        language = self.compilation.interface.language
        for k in list(schema.keys()):
            value = schema[k]['default_value']
            if value in (None, ''):
                continue
            if value.startswith('=REFERENCE_VALUE('):
                parser = formulas.Parser()
                ast = parser.ast(value)[1].compile()
                try:
                    resolved = ast()
                except schedula.utils.exc.DispatcherError as e:
                    raise UserError(e.args[0] % e.args[1:])
                resolved = self._normalize_formula_value(resolved)
                self._apply_default_to_mapping(
                    defaults, k, schema[k], resolved)
                continue
            if value.startswith('='):
                continue
            resolved = self._resolve_literal_schema_default(
                schema[k], value, language)
            self._apply_default_to_mapping(defaults, k, schema[k], resolved)
        return defaults


class AnalysisSheetSample(ModelSQL):
    'Analysis Sheet - Sample'
    __name__ = 'lims.analysis_sheet-lims.sample'

    sheet = fields.Many2One('lims.analysis_sheet', 'Analysis sheet',
        ondelete='CASCADE', select=True, required=True)
    sample = fields.Many2One('lims.sample', 'Sample',
        ondelete='CASCADE', select=True, required=True)


class OpenAnalysisSheetData(Wizard):
    'Open Analysis Sheet Data'
    __name__ = 'lims.analysis_sheet.open_data'

    start = StateAction('lims_interface.act_open_compilation_data')

    def do_start(self, action):
        AnalysisSheet = Pool().get('lims.analysis_sheet')

        context = {
            'lims_analysis_sheet': None,
            'lims_interface_compilation': None,
            'lims_interface_table': None,
            'lims_interface_readonly': False,
            }
        domain = [('compilation', '=', None)]
        name = ''

        sheet_id = Transaction().context.get('active_id', None)
        if sheet_id:
            sheet = AnalysisSheet(sheet_id)
            readonly = (sheet.state in ('validated', 'done', 'annulled'))
            context['lims_analysis_sheet'] = sheet.id
            context['lims_interface_compilation'] = sheet.compilation.id
            context['lims_interface_table'] = sheet.compilation.table.id
            context['lims_interface_readonly'] = readonly
            domain = [('compilation', '=', sheet.compilation.id)]
            name = ' (%s - %s)' % (sheet.number, sheet.template.name)
        action['pyson_context'] = PYSONEncoder().encode(context)
        action['pyson_domain'] = PYSONEncoder().encode(domain)
        action['name'] += name
        return action, {}


class ExportAnalysisSheetFileStart(ModelView):
    'Export Analysis Sheet File'
    __name__ = 'lims.analysis_sheet.export_file.start'

    file = fields.Binary('File', readonly=True)


class ExportAnalysisSheetFile(Wizard):
    'Export Analysis Sheet File'
    __name__ = 'lims.analysis_sheet.export_file'

    start = StateTransition()
    export_ = StateView('lims.analysis_sheet.export_file.start',
        'lims_analysis_sheet.analysis_sheet_export_start_view_form', [
            Button('Close', 'end', 'tryton-close'),
            ])

    def _get_analysis_sheet_id(self):
        return Transaction().context.get('lims_analysis_sheet',
            Transaction().context.get('active_id', None))

    def transition_start(self):
        AnalysisSheet = Pool().get('lims.analysis_sheet')

        sheet_id = self._get_analysis_sheet_id()
        if not sheet_id:
            return 'end'

        sheet = AnalysisSheet(sheet_id)
        if sheet.state == 'draft':
            return 'end'

        file_type = sheet.template.interface.export_file_type
        if not file_type:
            return 'end'

        return 'export_'

    def default_export_(self, fields):
        file_ = self.get_file(self._get_analysis_sheet_id())
        cast = self.export_.__class__.file.cast
        return {
            'file': cast(file_) if file_ else None,
            }

    def get_file(self, sheet_id):
        AnalysisSheet = Pool().get('lims.analysis_sheet')
        sheet = AnalysisSheet(sheet_id)
        file_type = sheet.template.interface.export_file_type
        return getattr(self, 'export_%s' % file_type)(sheet)

    def export_csv(self, sheet, newline='\n'):
        pool = Pool()
        Column = pool.get('lims.interface.column')
        Data = pool.get('lims.interface.data')

        columns = Column.search([
            ('interface', '=', sheet.template.interface),
            ('destination_column', '!=', None),
            ], order=[('destination_column', 'ASC')])
        if not columns:
            return
        cols = [c.alias for c in columns]

        separator = {
            'comma': ',',
            'colon': ':',
            'semicolon': ';',
            'tab': '\t',
            'space': ' ',
            'other': sheet.template.interface.export_field_separator_other,
            }
        delimiter = separator[sheet.template.interface.export_field_separator]

        order = None
        if sheet.template.interface.export_order_field:
            order = [(sheet.template.interface.export_order_field.alias,
                'ASC')]

        file_ = StringIO(newline=newline)
        with Transaction().set_context(
                lims_interface_compilation=sheet.compilation.id,
                lims_interface_table=sheet.compilation.table.id):
            lines = Data.search([(
                'compilation', '=', sheet.compilation.id),
                ], order=order)
            for line in lines:
                entry = ''
                for field in cols:
                    if entry:
                        entry += delimiter
                    val = getattr(line, field)
                    entry += str(val if val is not None else '')
                entry += newline
                file_.write(entry)

        if not file_:
            return

        return str(file_.getvalue()).encode('utf-8')

    def export_txt(self, sheet):
        return

    def export_excel(self, sheet):
        return


class ExportAnalysisSheetDataStart(ModelView):
    'Export Analysis Sheets Data'
    __name__ = 'lims.analysis_sheet.export_data.start'

    sheets = fields.Many2Many('lims.analysis_sheet', None, None, 'Sheets',
        help='Leave empty to export the sheets that match the filters')
    date_from = fields.Date('Date from',
        states={
            'required': ~Bool(Eval('sheets')),
            'invisible': Bool(Eval('sheets')),
            },
        depends=['sheets'])
    date_to = fields.Date('Date to',
        states={
            'required': ~Bool(Eval('sheets')),
            'invisible': Bool(Eval('sheets')),
            },
        depends=['sheets'])
    sheet_states = fields.MultiSelection('get_sheet_states', 'States',
        states={'invisible': Bool(Eval('sheets'))},
        depends=['sheets'])
    laboratory = fields.Many2One('lims.laboratory', 'Laboratory',
        states={'invisible': Bool(Eval('sheets'))},
        depends=['sheets'])
    templates = fields.Many2Many('lims.template.analysis_sheet', None, None,
        'Templates', states={'invisible': Bool(Eval('sheets'))},
        depends=['sheets'])

    @classmethod
    def get_sheet_states(cls):
        AnalysisSheet = Pool().get('lims.analysis_sheet')
        return AnalysisSheet.fields_get(['state'])['state']['selection']


class ExportAnalysisSheetDataResult(ModelView):
    'Export Analysis Sheets Data'
    __name__ = 'lims.analysis_sheet.export_data.result'

    file = fields.Binary('File', readonly=True, filename='file_name')
    file_name = fields.Char('File Name', readonly=True)


class ExportAnalysisSheetData(Wizard):
    'Export Analysis Sheets Data'
    __name__ = 'lims.analysis_sheet.export_data'

    start = StateView('lims.analysis_sheet.export_data.start',
        'lims_analysis_sheet.analysis_sheet_export_data_start_view_form', [
            Button('Cancel', 'end', 'tryton-cancel'),
            Button('Export', 'check', 'tryton-ok', default=True),
            ])
    check = StateTransition()
    result = StateView('lims.analysis_sheet.export_data.result',
        'lims_analysis_sheet.analysis_sheet_export_data_result_view_form', [
            Button('Close', 'end', 'tryton-close'),
            ])

    def default_start(self, fields):
        Date = Pool().get('ir.date')
        context = Transaction().context
        today = Date.today()
        sheets = []
        if context.get('active_model') == 'lims.analysis_sheet':
            sheets = list(context.get('active_ids') or [])
        return {
            'sheets': sheets,
            'date_from': today.replace(day=1),
            'date_to': today,
            'sheet_states': ['validated', 'done'],
            'templates': [],
            }

    def transition_check(self):
        if not self._get_sheets():
            raise UserError(gettext(
                'lims_analysis_sheet.msg_export_data_no_sheets'))
        return 'result'

    def default_result(self, fields):
        cast = self.result.__class__.file.cast
        if self.start.sheets:
            file_name = 'analysis_sheets.xlsx'
        else:
            file_name = 'analysis_sheets_%s_%s.xlsx' % (
                self.start.date_from.strftime('%Y%m%d'),
                self.start.date_to.strftime('%Y%m%d'))
        return {
            'file': cast(self.get_file(self._get_sheets())),
            'file_name': file_name,
            }

    def _get_sheets(self):
        AnalysisSheet = Pool().get('lims.analysis_sheet')

        if self.start.sheets:
            sheets = list(self.start.sheets)
        else:
            domain = [
                ('date2', '>=', self.start.date_from),
                ('date2', '<=', self.start.date_to),
                ]
            if self.start.sheet_states:
                domain.append(('state', 'in', self.start.sheet_states))
            if self.start.laboratory:
                domain.append(('laboratory', '=', self.start.laboratory.id))
            if self.start.templates:
                domain.append(('template', 'in',
                    [t.id for t in self.start.templates]))
            sheets = AnalysisSheet.search(domain)
        sheets = [s for s in sheets if s.compilation and s.compilation.table]
        return sorted(sheets, key=lambda s: (
            s.compilation.date_time or datetime.min, s.number or ''))

    def get_file(self, sheets):
        pool = Pool()
        AnalysisSheet = pool.get('lims.analysis_sheet')
        NotebookLine = pool.get('lims.notebook.line')

        sheet_fields = AnalysisSheet.fields_get(
            ['number', 'date2', 'state', 'template', 'planning_date',
                'activated_date', 'validated_date', 'confirmed_date'])
        line_fields = NotebookLine.fields_get(['sample', 'fraction',
            'product_type', 'matrix', 'analysis', 'method', 'annulled'])
        header = [
            sheet_fields['number']['string'],
            sheet_fields['date2']['string'],
            sheet_fields['state']['string'],
            sheet_fields['template']['string'],
            sheet_fields['planning_date']['string'],
            sheet_fields['activated_date']['string'],
            sheet_fields['validated_date']['string'],
            sheet_fields['confirmed_date']['string'],
            line_fields['sample']['string'],
            line_fields['fraction']['string'],
            line_fields['product_type']['string'],
            line_fields['matrix']['string'],
            line_fields['analysis']['string'],
            line_fields['method']['string'],
            line_fields['annulled']['string'],
            ]
        state_names = dict(sheet_fields['state']['selection'])
        positions = {s.compilation.id: i for i, s in enumerate(sheets)}

        groups = {}
        table_columns = {}
        for sheet in sheets:
            table = sheet.compilation.table
            if table.id not in table_columns:
                table_columns[table.id] = [f for f in table.fields_
                    if self._is_exportable(f)]
            columns = table_columns[table.id]
            interface = sheet.compilation.interface
            key = (interface.id,
                tuple((f.name, f.string, f.type) for f in columns))
            group = groups.setdefault(key, {
                'name': interface.rec_name,
                'columns': columns,
                'tables': {},
                })
            group['tables'].setdefault(table.id, []).append(sheet)

        workbook = Workbook()
        titles = set()
        for index, group in enumerate(groups.values()):
            title = self._get_worksheet_title(group['name'], titles)
            if index == 0:
                worksheet = workbook.active
                worksheet.title = title
            else:
                worksheet = workbook.create_sheet(title)

            columns = group['columns']
            columns_names = {f.string for f in columns}
            fixed = [i for i, name in enumerate(header)
                if name not in columns_names]
            worksheet.append([header[i] for i in fixed]
                + [f.string for f in columns])
            for cell in worksheet[1]:
                cell.font = Font(bold=True)
            worksheet.freeze_panes = 'A2'

            for fixed_values, values in self._get_rows(group['tables'],
                    columns, state_names, positions):
                worksheet.append([self._clean_cell_value(v)
                    for v in [fixed_values[i] for i in fixed] + values])
            worksheet.auto_filter.ref = worksheet.dimensions

        file_ = BytesIO()
        workbook.save(file_)
        return file_.getvalue()

    def _get_rows(self, tables, columns, state_names, positions):
        Data = Pool().get('lims.interface.data')
        cursor = Transaction().connection.cursor()

        sheets_info = {}
        for sheets in tables.values():
            for sheet in sheets:
                planning_date = sheet.planning_date
                if not planning_date and sheet.create_date:
                    planning_date = self._get_local_datetime(
                        sheet.create_date).date()
                sheets_info[sheet.compilation.id] = [
                    sheet.number,
                    sheet.date2,
                    state_names.get(sheet.state, sheet.state),
                    sheet.template.rec_name,
                    planning_date,
                    self._get_local_datetime(sheet.activated_date),
                    self._get_local_datetime(sheet.validated_date),
                    self._get_local_datetime(sheet.confirmed_date),
                    ]

        selections = {}
        for field in columns:
            if field.type == 'selection':
                selections[field.name] = dict(tuple(v.split(':', 1))
                    for v in (field.selection or '').splitlines() if v)

        fields_names = ['compilation', 'notebook_line', 'annulled'] + [
            f.name for f in columns]
        rows = []
        for table_id, sheets in tables.items():
            with Transaction().set_context(lims_interface_table=table_id):
                query = Data.search([
                    ('compilation', 'in', [s.compilation.id for s in sheets]),
                    ], query=True)
                cursor.execute(*query)
                ids = [r[0] for r in cursor.fetchall()]
                for sub_ids in grouped_slice(ids):
                    rows.extend(Data.read(list(sub_ids), fields_names))
        rows.sort(key=lambda r: (positions[r['compilation']], r['id']))

        lines_info = self._get_notebook_lines_info(
            [r['notebook_line'] for r in rows if r['notebook_line']])
        empty_line_info = [None] * 6

        for row in rows:
            yield (sheets_info[row['compilation']]
                + lines_info.get(row['notebook_line'], empty_line_info)
                + [bool(row['annulled'])],
                [self._get_cell_value(f, row, selections) for f in columns])

    def _get_notebook_lines_info(self, line_ids):
        NotebookLine = Pool().get('lims.notebook.line')

        res = {}
        for sub_ids in grouped_slice(list(set(line_ids))):
            for line in NotebookLine.browse(list(sub_ids)):
                fraction = line.notebook.fraction
                sample = fraction.sample
                res[line.id] = [
                    sample.number,
                    fraction.number,
                    sample.product_type.rec_name,
                    sample.matrix.rec_name,
                    line.analysis.rec_name,
                    line.method.rec_name if line.method else None,
                    ]
        return res

    @staticmethod
    def _get_local_datetime(value):
        Company = Pool().get('company.company')
        if not value:
            return None
        company_id = Transaction().context.get('company')
        if company_id:
            value = Company(company_id).convert_timezone_datetime(
                value).replace(tzinfo=None)
        return value.replace(microsecond=0)

    @staticmethod
    def _is_exportable(field):
        return (not field.invisible and not field.group
            and field.type not in ('binary', 'icon', 'image'))

    @staticmethod
    def _get_cell_value(field, row, selections):
        value = row.get(field.name)
        if value is None:
            return None
        if field.type == 'many2one':
            related = row.get(field.name + '.')
            return related.get('rec_name') if related else None
        if field.type == 'selection':
            return selections[field.name].get(value, value)
        return value

    @staticmethod
    def _clean_cell_value(value):
        if isinstance(value, str):
            return ILLEGAL_CHARACTERS_RE.sub('', value)
        return value

    @staticmethod
    def _get_worksheet_title(name, used):
        name = re.sub(r'[\\/*?:\[\]]', ' ', name or '').strip()[:31]
        name = name or 'Sheet'
        title, count = name, 2
        while title.lower() in used:
            suffix = ' (%s)' % count
            title = name[:31 - len(suffix)] + suffix
            count += 1
        used.add(title.lower())
        return title


class PrintAnalysisSheetReportAsk(ModelView):
    'Analysis Sheet Report'
    __name__ = 'lims.analysis_sheet.print_report.ask'

    print_expression_column = fields.Boolean('Print formula column')


class PrintAnalysisSheetReport(Wizard):
    'Analysis Sheet Report'
    __name__ = 'lims.analysis_sheet.print_report'

    start = StateTransition()
    ask = StateView('lims.analysis_sheet.print_report.ask',
        'lims_analysis_sheet.analysis_sheet_print_report_ask_view_form', [
            Button('Cancel', 'end', 'tryton-cancel'),
            Button('Print', 'print_', 'tryton-ok', default=True),
            ])
    print_ = StateAction('lims_analysis_sheet.report_analysis_sheet')

    def _get_analysis_sheet_ids(self):
        if Transaction().context.get('lims_analysis_sheet'):
            return [Transaction().context['lims_analysis_sheet']]
        return Transaction().context.get('active_ids', [])

    def transition_start(self):
        pool = Pool()
        AnalysisSheet = pool.get('lims.analysis_sheet')

        sheet_ids = self._get_analysis_sheet_ids()
        if not sheet_ids:
            return 'end'

        template, sheets_to_print = None, []
        for sheet in AnalysisSheet.browse(sheet_ids):
            if sheet.state == 'draft':
                continue
            if not sheet.template.report:
                raise UserError(gettext(
                    'lims_analysis_sheet.msg_template_not_report',
                    template=sheet.template.rec_name))
            if template and template != sheet.template:
                raise UserError(gettext(
                    'lims_analysis_sheet.msg_sheets_different_templates'))
            template = sheet.template
            sheets_to_print.append(sheet)
        if not sheets_to_print:
            return 'end'

        return 'ask'

    def do_print_(self, action):
        pool = Pool()
        AnalysisSheet = pool.get('lims.analysis_sheet')

        sheet_ids = self._get_analysis_sheet_ids()
        if len(sheet_ids) == 1:
            sheet = AnalysisSheet(sheet_ids[0])
            report_name = sheet.template.report.report_name
            AnalysisSheetReport = pool.get(report_name, type='report')
            result = AnalysisSheetReport.execute([sheet.id], {
                'execute': True, 'ids': sheet_ids,
                'print_expression_column': self.ask.print_expression_column})
            AnalysisSheet.write([sheet], {
                'report_format': result[0],
                'report_cache': result[1],
                })

        data = {'ids': sheet_ids}
        return action, data


class AnalysisSheetReport(Report):
    'Analysis Sheet Report'
    __name__ = 'lims.analysis_sheet.report'

    @classmethod
    def execute(cls, ids, data):
        pool = Pool()
        AnalysisSheet = pool.get('lims.analysis_sheet')

        if not data.get('execute', False):
            sheet_ids = data.get('ids')
            if len(sheet_ids) == 1:
                sheet = AnalysisSheet(sheet_ids[0])
                if sheet.report_cache:
                    return (sheet.report_format, sheet.report_cache,
                        False, sheet.number)
        return super().execute(ids, data)

    @classmethod
    def _get_records(cls, ids, model, data):
        return []

    @classmethod
    def get_context(cls, records, header, data):
        pool = Pool()
        AnalysisSheet = pool.get('lims.analysis_sheet')
        Field = pool.get('lims.interface.table.field')
        Data = pool.get('lims.interface.data')

        report_context = super().get_context(records, header, data)

        sheet_ids = data.get('ids')
        sheets = AnalysisSheet.browse(sheet_ids)
        sheet = sheets[0]

        report_context['sheets'] = sheets
        report_context['sheet'] = sheet

        limit = 20
        alias = []
        print_expression_column = data.get('print_expression_column')

        # Columns
        columns = {}
        i = 0
        fields = Field.search([('table', '=', sheet.compilation.table.id)])
        for field in fields:
            if not print_expression_column and field.formula:
                continue
            alias.append(field.name)
            columns[i] = field.string
            i += 1
        for x in range(i, limit):
            columns[x] = ''
        report_context['columns'] = columns

        # Rows
        rows = []
        for s in sheets:
            with Transaction().set_context(
                    lims_interface_table=s.compilation.table.id):
                lines = Data.search([('compilation', '=', s.compilation.id)])
                for line in lines:
                    row = {}
                    i = 0
                    for field_name in alias:
                        row[i] = getattr(line, field_name)
                        i += 1
                    for x in range(i, limit):
                        row[x] = ''
                    rows.append(row)
        report_context['rows'] = rows

        return report_context


class ImportAnalysisSheetFileStart(ModelView):
    'Import Analysis Sheet File'
    __name__ = 'lims.analysis_sheet.import_file.start'

    origin_file = fields.Binary('Origin File', filename='file_name',
        required=True)
    file_name = fields.Char('Name')


class ImportAnalysisSheetFile(Wizard):
    'Import Analysis Sheet File'
    __name__ = 'lims.analysis_sheet.import_file'

    start = StateTransition()
    ask_file = StateView('lims.analysis_sheet.import_file.start',
        'lims_analysis_sheet.analysis_sheet_import_start_view_form', [
            Button('Cancel', 'end', 'tryton-cancel'),
            Button('Collect', 'collect', 'tryton-ok', default=True),
            ])
    collect = StateTransition()

    def _get_analysis_sheet_id(self):
        return Transaction().context.get('lims_analysis_sheet',
            Transaction().context.get('active_id', None))

    def transition_start(self):
        AnalysisSheet = Pool().get('lims.analysis_sheet')

        sheet_id = self._get_analysis_sheet_id()
        if not sheet_id:
            return 'end'

        sheet = AnalysisSheet(sheet_id)
        if sheet.state != 'active':
            return 'end'

        return 'ask_file'

    def transition_collect(self):
        pool = Pool()
        AnalysisSheet = pool.get('lims.analysis_sheet')
        CompilationOrigin = pool.get('lims.interface.compilation.origin')

        sheet_id = self._get_analysis_sheet_id()
        sheet = AnalysisSheet(sheet_id)

        origin = CompilationOrigin(
            compilation=sheet.compilation.id,
            origin_file=self.ask_file.origin_file,
            file_name=self.ask_file.file_name,
            )
        origin.save()

        sheet.compilation.collect([sheet.compilation])
        return 'end'

    def end(self):
        return 'reload'


class OpenAnalysisSheetSample(Wizard):
    'Open Analysis Sheet Samples'
    __name__ = 'lims.analysis_sheet.open_sample'

    start = StateAction('lims.act_lims_notebook_list')

    def _get_analysis_sheet_id(self):
        return Transaction().context.get('lims_analysis_sheet',
            Transaction().context.get('active_id', None))

    def do_start(self, action):
        cursor = Transaction().connection.cursor()
        pool = Pool()
        AnalysisSheet = pool.get('lims.analysis_sheet')
        notebook_line = pool.get('lims.notebook.line').__table__()

        sheet_id = self._get_analysis_sheet_id()
        if not sheet_id:
            return 'end'

        sheet = AnalysisSheet(sheet_id)
        sql_table = Table(sheet.compilation.table.name)
        sql_join = sql_table.join(notebook_line,
            condition=sql_table.notebook_line == notebook_line.id)
        cursor.execute(*sql_join.select(notebook_line.notebook,
            where=sql_table.compilation == sheet.compilation.id))

        samples = set()
        for x in cursor.fetchall():
            samples.add(x[0])

        domain = [('id', 'in', list(samples))]
        action['pyson_domain'] = PYSONEncoder().encode(domain)
        action['name'] += ' (%s - %s)' % (sheet.number, sheet.template.name)
        return action, {}
