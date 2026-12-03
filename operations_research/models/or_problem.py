import hashlib
import json
import logging
import time

from dateutil.relativedelta import relativedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command, Domain
from odoo.tools import config
from odoo.tools.safe_eval import safe_eval, datetime as safe_datetime, dateutil as safe_dateutil, time as safe_time

from ..tools import linear
from .or_run import SOLVER_STATUS
from .res_config_settings import default_solver_threads

_logger = logging.getLogger(__name__)

NUMERIC_TYPES = ('float', 'integer', 'monetary')
# Writes to these fields are not configuration changes (chatter, activities, followers).
NON_CONFIG_PREFIXES = ('message_', 'activity_', 'website_message_')
MATCH_TYPES = ('char', 'selection', 'many2one', 'integer', 'boolean')
MAX_CONFLICT_ANALYSIS_LINES = 20


def _or_round(value):
    value = round(value, 4)
    return ('%d' % value) if value == int(value) else ('%s' % value)


def field_value_key(value):
    """Normalise a field value so two values can be compared (m2o by id)."""
    if isinstance(value, models.BaseModel):
        return value.id if len(value) <= 1 else tuple(sorted(value.ids))
    return value


class OrProblem(models.Model):
    _name = 'or.problem'
    _description = 'Optimization Problem'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'sequence, name, id'
    _check_company_auto = True

    name = fields.Char(required=True, translate=True, tracking=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    description = fields.Html(translate=True)
    company_id = fields.Many2one('res.company', required=True, index=True,
                                 default=lambda self: self.env.company)
    problem_type = fields.Selection(
        [('lp', 'Linear / Integer Program'), ('assignment', 'Assignment')],
        string='Problem Type', required=True, default='lp', tracking=True)

    # ------------------------------------------------------------------
    # Records the problem works on (any model, including custom addons)
    # ------------------------------------------------------------------
    model_id = fields.Many2one(
        'ir.model', string='Records', required=True, ondelete='cascade', tracking=True,
        domain=[('transient', '=', False), ('abstract', '=', False)])
    model_name = fields.Char(related='model_id.model', string='Model Technical Name', store=True)
    domain = fields.Char(string='Records Filter', default='[]',
                         help="Only records matching this filter take part in the problem.")
    record_count = fields.Integer(compute='_compute_record_count', string='Matching Records')

    # ------------------------------------------------------------------
    # LP / MIP: one decision variable per record
    # ------------------------------------------------------------------
    var_field_id = fields.Many2one(
        'ir.model.fields', string='Odoo Fills In', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('float', 'integer', 'monetary', 'boolean'))]",
        help="The solver computes a value for this field on every record; Apply writes it back.")
    var_type = fields.Selection(
        [('continuous', 'Decimals'), ('integer', 'Whole Numbers'), ('binary', 'Yes / No')],
        string='Kind of Number', default='continuous', required=True,
        help="Decimals for kilos or hours, whole numbers for pieces or people, Yes / No to pick or skip.")
    lb_value = fields.Float(string='Minimum', default=0.0)
    lb_field_id = fields.Many2one(
        'ir.model.fields', string='Minimum From Field', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('float', 'integer', 'monetary'))]")
    ub_infinite = fields.Boolean(string='No Maximum', default=True)
    ub_value = fields.Float(string='Maximum', default=0.0)
    ub_field_id = fields.Many2one(
        'ir.model.fields', string='Maximum From Field', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('float', 'integer', 'monetary'))]")
    objective_sense = fields.Selection(
        [('max', 'Maximize'), ('min', 'Minimize')], string='Goal', default='max', required=True)
    objective_field_id = fields.Many2one(
        'ir.model.fields', string='Objective Coefficient', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('float', 'integer', 'monetary'))]",
        help="Objective = sum over records of (this field x decision value). "
             "Leave empty to just look for any feasible solution.")
    objective_path = fields.Char(
        string='Value of One Unit', compute='_compute_objective_path', store=True, readonly=False,
        help="Value per unit to maximize or minimize. Can follow links, e.g. Product > Sales Price.")
    constraint_ids = fields.One2many('or.problem.constraint', 'problem_id', string='Constraints',
                                     copy=True)

    # ------------------------------------------------------------------
    # Assignment: each record (task) gets one resource (record of another model)
    # ------------------------------------------------------------------
    assign_field_id = fields.Many2one(
        'ir.model.fields', string='Assigned Field', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', '=', 'many2one')]",
        help="Many2one field on the records that receives the chosen resource.")
    assign_model_name = fields.Char(related='assign_field_id.relation', string='Resource Model')
    assign_domain = fields.Char(string='Resources Filter', default='[]')
    assign_cost_mode = fields.Selection(
        [('constant', 'Same for every pair'),
         ('resource', 'Resource field'),
         ('product', 'Record field x resource field')],
        string='Cost', default='resource', required=True)
    assign_task_weight_field_id = fields.Many2one(
        'ir.model.fields', string='Record Weight', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('float', 'integer', 'monetary'))]")
    assign_resource_cost_field_id = fields.Many2one(
        'ir.model.fields', string='Resource Cost', ondelete='set null',
        domain="[('model', '=', assign_model_name), ('ttype', 'in', ('float', 'integer', 'monetary'))]")
    assign_cost_factor = fields.Float(
        string='Cost Factor', default=1.0, digits=(16, 10),
        help="Multiplies every cost, e.g. 1/60 = 0.0166666667 when the record weight is in minutes "
             "and the resource cost is per hour.")
    assign_task_load_field_id = fields.Many2one(
        'ir.model.fields', string='Record Load', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('float', 'integer', 'monetary'))]",
        help="Capacity consumed by each record. Empty = 1 per record.")
    assign_capacity_field_id = fields.Many2one(
        'ir.model.fields', string='Resource Capacity', ondelete='set null',
        domain="[('model', '=', assign_model_name), ('ttype', 'in', ('float', 'integer', 'monetary'))]",
        help="Empty = each resource takes at most one record.")
    assign_task_match_field_id = fields.Many2one(
        'ir.model.fields', string='Record Match Field', ondelete='set null',
        domain="[('model_id', '=', model_id), "
               "('ttype', 'in', ('char', 'selection', 'many2one', 'integer', 'boolean'))]")
    assign_resource_match_field_id = fields.Many2one(
        'ir.model.fields', string='Resource Match Field', ondelete='set null',
        domain="[('model', '=', assign_model_name), "
               "('ttype', 'in', ('char', 'selection', 'many2one', 'integer', 'boolean'))]")
    assign_mismatch_policy = fields.Selection(
        [('ignore', 'Ignore'), ('penalty', 'Add penalty'), ('forbid', 'Forbid')],
        string='When Not Matching', default='forbid', required=True)
    assign_mismatch_penalty = fields.Float(string='Mismatch Penalty', default=100.0)
    assign_all = fields.Boolean(string='Every Record Must Be Assigned', default=True)
    assign_unassigned_penalty = fields.Float(
        string='Unassigned Penalty', default=0.0,
        help="Cost of leaving a record unassigned (when minimizing). 0 = automatic: higher than any "
             "assignment, so records are left out only when no resource can take them.")

    # ------------------------------------------------------------------
    # Solver parameters
    # ------------------------------------------------------------------
    time_limit = fields.Integer(string='Time Limit (s)',
                                default=lambda self: self._default_param('time_limit', 30))
    mip_gap = fields.Float(string='Accepted Gap (%)', default=0.0,
                           help="Stop integer search when the solution is within this % of the best bound.")
    num_workers = fields.Integer(string='Solver Threads',
                                 default=lambda self: self._default_param('num_workers', default_solver_threads()))

    # ------------------------------------------------------------------
    # Scenarios
    # ------------------------------------------------------------------
    parent_id = fields.Many2one('or.problem', string='Base Problem', index=True, ondelete='cascade',
                                check_company=True, copy=False)
    scenario_ids = fields.One2many('or.problem', 'parent_id', string='Scenarios',
                                   context={'active_test': False})
    scenario_count = fields.Integer(compute='_compute_scenario_count')
    is_scenario = fields.Boolean(compute='_compute_is_scenario', store=True)

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------
    schedule_active = fields.Boolean(string='Run Automatically', copy=False, tracking=True)
    schedule_interval_number = fields.Integer(string='Every', default=1)
    schedule_interval_type = fields.Selection(
        [('hours', 'Hours'), ('days', 'Days'), ('weeks', 'Weeks'), ('months', 'Months')],
        string='Interval Unit', default='days')
    schedule_next_date = fields.Datetime(string='Next Run', copy=False)
    schedule_user_id = fields.Many2one('res.users', string='Run As', copy=False,
                                       default=lambda self: self.env.user,
                                       help="Scheduled runs read data with this user's access rights. "
                                            "Only an Optimization Manager can choose another user.")
    schedule_auto_apply = fields.Boolean(
        string='Apply Automatically', groups='operations_research.group_or_manager', copy=False,
        help="Apply results automatically when the plan is proven best (or within the accepted gap; "
             "delivery routes: as soon as a plan is found) and no record changed since solving. "
             "The 'Run As' user must be an Optimization Manager.")

    run_ids = fields.One2many('or.run', 'problem_id', string='Runs')
    run_count = fields.Integer(compute='_compute_run_stats')
    last_run_id = fields.Many2one('or.run', compute='_compute_run_stats')
    last_objective = fields.Float(compute='_compute_run_stats', string='Last Goal Value')
    last_run_status = fields.Selection(SOLVER_STATUS, compute='_compute_run_stats', string='Last Status')

    _time_limit_positive = models.Constraint('CHECK(time_limit > 0)',
                                             'The time limit must be positive.')
    _mip_gap_range = models.Constraint('CHECK(mip_gap >= 0 AND mip_gap < 100)',
                                       'The accepted gap must be between 0 and 100%.')
    _num_workers_positive = models.Constraint('CHECK(num_workers > 0)',
                                              'The number of solver threads must be positive.')
    _schedule_interval_positive = models.Constraint(
        'CHECK(schedule_interval_number > 0)', 'The schedule interval must be positive.')

    # ------------------------------------------------------------------
    # Security: scheduled runs must not let a non-manager borrow someone else's rights
    # ------------------------------------------------------------------
    def _or_is_manager(self):
        return self.env.su or self.env.user.has_group('operations_research.group_or_manager')

    def _or_check_schedule_user(self, vals):
        user_id = vals.get('schedule_user_id')
        if user_id and user_id != self.env.uid and not self._or_is_manager():
            raise AccessError(self.env._(
                "Only an Optimization Manager can make a problem run as another user."))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._or_check_schedule_user(vals)
        return super().create(vals_list)

    def write(self, vals):
        self._or_check_schedule_user(vals)
        res = super().write(vals)
        if any(not fname.startswith(NON_CONFIG_PREFIXES) for fname in vals):
            self._or_config_changed()
        return res

    def _or_config_changed(self):
        """A non-manager changed the problem (or one of its limits or vehicles).

        A manager approved automatic apply, and chose whose rights scheduled runs use, for the
        configuration they saw. After a change by someone else both are taken back: automatic
        apply is turned off and scheduled runs use the rights of the person who made the change,
        so nobody can point a manager's rights at data they may not read themselves.
        """
        if self._or_is_manager():
            return
        problems = self.sudo().exists()
        user = self.env.user
        auto = problems.filtered('schedule_auto_apply')
        if auto:
            auto.schedule_auto_apply = False
            for problem in auto:
                problem.message_post(body=self.env._(
                    "Automatic apply was turned off because %s changed the problem. "
                    "An Optimization Manager can turn it on again.", user.name))
        borrowed = problems.filtered(lambda p: p.schedule_user_id and p.schedule_user_id != user)
        for problem in borrowed:
            previous = problem.schedule_user_id
            problem.schedule_user_id = user
            problem.message_post(body=self.env._(
                "Scheduled runs now use the access rights of %(user)s, who changed the problem "
                "(they used the rights of %(previous)s). An Optimization Manager can choose another "
                "user again.", user=user.name, previous=previous.name))

    # ------------------------------------------------------------------
    # Defaults / computes
    # ------------------------------------------------------------------
    @api.model
    def _default_param(self, key, default):
        value = self.env['ir.config_parameter'].sudo().get_param('operations_research.%s' % key)
        try:
            return int(value) if value else default
        except ValueError:
            return default

    @api.depends('model_name', 'domain')
    def _compute_record_count(self):
        for problem in self:
            try:
                problem.record_count = problem._or_get_records(raise_if_empty=False, count=True)
            except Exception:  # noqa: BLE001 - invalid domain while editing: show 0
                problem.record_count = 0

    @api.depends('objective_field_id')
    def _compute_objective_path(self):
        for problem in self:
            if problem.objective_field_id:
                problem.objective_path = problem.objective_field_id.name

    @api.depends('scenario_ids')
    def _compute_scenario_count(self):
        for problem in self:
            problem.scenario_count = len(problem.with_context(active_test=False).scenario_ids)

    @api.depends('parent_id')
    def _compute_is_scenario(self):
        for problem in self:
            problem.is_scenario = bool(problem.parent_id)

    def _compute_run_stats(self):
        data = self.env['or.run']._read_group(
            [('problem_id', 'in', self.ids)], ['problem_id'], ['__count', 'id:max'])
        stats = {problem.id: (count, last_id) for problem, count, last_id in data}
        for problem in self:
            count, last_id = stats.get(problem.id, (0, False))
            last_run = self.env['or.run'].browse(last_id)
            problem.run_count = count
            problem.last_run_id = last_run
            problem.last_objective = last_run.objective_value
            problem.last_run_status = last_run.solver_status

    @api.ondelete(at_uninstall=False)
    def _unlink_except_running(self):
        if self.env['or.run'].sudo().search_count(
                [('problem_id', 'in', self.ids), ('state', '=', 'running')], limit=1):
            raise UserError(self.env._("You cannot delete a problem while one of its runs is solving."))

    # ------------------------------------------------------------------
    # Onchanges / constraints
    # ------------------------------------------------------------------
    @api.onchange('model_id')
    def _onchange_model_id(self):
        for problem in self:
            for fname in problem._or_model_field_names():
                if problem[fname] and problem[fname].model_id != problem.model_id:
                    problem[fname] = False
            problem.constraint_ids = [Command.clear()]
            problem.domain = '[]'

    @api.onchange('var_field_id')
    def _onchange_var_field_id(self):
        for problem in self:
            if problem.var_field_id.ttype == 'boolean':
                problem.var_type = 'binary'
            elif problem.var_field_id.ttype == 'integer' and problem.var_type == 'continuous':
                problem.var_type = 'integer'

    def _or_model_field_names(self):
        """Many2one(ir.model.fields) whose field must belong to ``model_id``."""
        return ['var_field_id', 'lb_field_id', 'ub_field_id', 'objective_field_id',
                'assign_field_id', 'assign_task_weight_field_id', 'assign_task_load_field_id',
                'assign_task_match_field_id']

    @api.constrains('parent_id', 'problem_type')
    def _check_parent_id(self):
        for problem in self:
            if problem.parent_id.parent_id or (problem.parent_id and problem.scenario_ids):
                raise ValidationError(self.env._("A scenario cannot be based on another scenario."))
            family = problem.parent_id | problem.with_context(active_test=False).scenario_ids
            if any(other.problem_type != problem.problem_type for other in family):
                raise ValidationError(self.env._("A scenario must keep the problem type of its base problem."))

    @api.constrains('model_id', 'var_field_id', 'lb_field_id', 'ub_field_id', 'objective_field_id',
                    'assign_field_id', 'assign_task_weight_field_id', 'assign_task_load_field_id',
                    'assign_task_match_field_id', 'var_type')
    def _check_fields_model(self):
        for problem in self:
            for fname in problem._or_model_field_names():
                field = problem[fname]
                if field and field.model_id != problem.model_id:
                    raise ValidationError(self.env._(
                        "Field %(field)s does not belong to model %(model)s.",
                        field=field.field_description, model=problem.model_id.name))
            if problem.var_field_id:
                problem._check_writable_field(problem.var_field_id)
                if problem.var_field_id.ttype == 'boolean' and problem.var_type != 'binary':
                    raise ValidationError(self.env._(
                        "A Yes/No field needs the kind of number 'Yes / No'."))
                if problem.var_field_id.ttype == 'integer' and problem.var_type == 'continuous':
                    raise ValidationError(self.env._(
                        "%(field)s holds whole numbers: choose the kind of number 'Whole Numbers' (or "
                        "'Yes / No'), otherwise rounding the result could break your limits.",
                        field=problem.var_field_id.field_description))
            if problem.assign_field_id:
                problem._check_writable_field(problem.assign_field_id)

    @api.constrains('assign_field_id', 'assign_resource_cost_field_id', 'assign_capacity_field_id',
                    'assign_resource_match_field_id')
    def _check_assign_resource_fields(self):
        for problem in self:
            relation = problem.assign_field_id.relation
            for fname in ('assign_resource_cost_field_id', 'assign_capacity_field_id',
                          'assign_resource_match_field_id'):
                field = problem[fname]
                if field and field.model != relation:
                    raise ValidationError(self.env._(
                        "Field %(field)s must belong to the resource model %(model)s.",
                        field=field.field_description, model=relation or '-'))

    @api.constrains('objective_path', 'model_id')
    def _check_objective_path(self):
        for problem in self:
            if problem.objective_path and problem.model_name in self.env:
                problem._or_check_path(problem.model_name, problem.objective_path)

    def _or_check_path(self, model_name, path):
        """A value path must follow many2one links and end on a number."""
        message = self._or_path_problem(model_name, path)
        if message:
            raise ValidationError(message)

    @api.model
    def _or_path_num(self, record, path, default=0.0):
        """Numeric value at ``path`` (e.g. 'product_id.standard_price') on ``record``."""
        if not path:
            return default
        value = record
        for part in path.split('.'):
            value = value[part]
            if isinstance(value, models.BaseModel) and not value:
                return default
        return float(value) if value not in (False, None) else default

    # ------------------------------------------------------------------
    # Values in one currency and one unit of measure
    # ------------------------------------------------------------------
    def _or_value(self, record, path, cache, default=0.0):
        """Number at ``path`` on ``record``, ready to add up with the other records:

        * money in another currency is converted to the company currency at today's rate;
        * a value per product unit (``product_id.list_price``, ``product_id.weight``...) is turned
          into a value per unit of the record's own quantity (a box of 12 counts 12 units).
        """
        value = self._or_path_num(record, path, default)
        if not value:
            return value
        holder, field = self._or_path_end(record, path)
        currency = self._or_currency_of(holder, field)
        if currency and currency != self.company_id.currency_id:
            value *= self._or_rate(currency, cache)
        if path.split('.')[0] == 'product_id':
            value *= self._or_qty_ratio(record, cache)
        return value

    def _or_currency_of(self, holder, field):
        """Currency of a money value (monetary field, or a price/cost field next to a currency)."""
        if not holder or field is None:
            return None
        if field.type == 'monetary':
            try:
                currency_field = field.get_currency_field(holder)
            except (AttributeError, TypeError):
                currency_field = getattr(field, 'currency_field', None) or 'currency_id'
        elif field.type == 'float' and any(word in field.name for word in ('price', 'cost', 'amount', 'revenue')):
            currency_field = 'currency_id'
        else:
            return None
        currency_def = holder._fields.get(currency_field)
        if currency_def is None or currency_def.type != 'many2one' or currency_def.comodel_name != 'res.currency':
            return None
        return holder[currency_field] or None

    def _or_rate(self, currency, cache):
        key = ('rate', currency.id)
        if key not in cache:
            company = self.company_id
            cache[key] = currency._convert(1.0, company.currency_id, company, fields.Date.context_today(self),
                                           round=False)
        return cache[key]

    def _or_qty_ratio(self, record, cache):
        """Product units in one unit of the record's quantity (1 when it has no product and unit)."""
        if self.problem_type != 'lp' or self.var_field_id.ttype == 'boolean':
            return 1.0
        product_def = record._fields.get('product_id')
        if product_def is None or product_def.type != 'many2one' or product_def.comodel_name != 'product.product':
            return 1.0
        for fname in ('product_uom_id', 'product_uom'):
            uom_def = record._fields.get(fname)
            if uom_def is not None and uom_def.type == 'many2one' and uom_def.comodel_name == 'uom.uom':
                uom, product_uom = record[fname], record.product_id.uom_id
                if not uom or not product_uom or uom == product_uom:
                    return 1.0
                key = ('uom', uom.id, product_uom.id)
                if key not in cache:
                    cache[key] = uom._compute_quantity(1.0, product_uom, round=False, raise_if_failure=False)
                return cache[key]
        return 1.0

    @api.constrains('domain', 'assign_domain')
    def _check_domains(self):
        for problem in self:
            for fname in ('domain', 'assign_domain'):
                try:
                    domain = problem._or_eval_domain(problem[fname])
                    Domain(domain)
                except Exception as e:  # noqa: BLE001
                    raise ValidationError(self.env._("Invalid filter: %(error)s", error=e)) from e

    def _check_writable_field(self, ir_field):
        model = self.env.get(ir_field.model)
        field = model._fields.get(ir_field.name) if model is not None else None
        if field is None:
            raise ValidationError(self.env._("Field %s no longer exists.", ir_field.name))
        writable = (field.store or field.inverse) and not (field.compute and not field.inverse and field.readonly)
        if not writable or field.related:
            raise ValidationError(self.env._(
                "Field %(field)s cannot be written (computed, related or not stored); "
                "choose a stored editable field.", field=ir_field.field_description))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _or_eval_context(self):
        # Only plain values: filters are written by Designers, and any record put here (such as
        # the current user) would let a filter call ORM methods, e.g. ``user.sudo().write(...)``.
        return {
            'uid': self.env.uid,
            'company_id': self.env.company.id,
            'company_ids': self.env.companies.ids,
            'datetime': safe_datetime,
            'dateutil': safe_dateutil,
            'time': safe_time,
            'context_today': lambda: fields.Date.context_today(self),
            'relativedelta': relativedelta,
        }

    def _or_eval_domain(self, domain_str):
        if not domain_str or not domain_str.strip():
            return []
        domain = safe_eval(domain_str, self._or_eval_context())
        if not isinstance(domain, (list, tuple)):
            raise ValueError(self.env._("A filter must be a list of conditions."))
        return list(domain)

    def _or_get_model(self, model_name=None):
        model_name = model_name or self.model_name
        if not model_name or model_name not in self.env:
            raise UserError(self.env._("Model %s is not installed.", model_name or '-'))
        return self.env[model_name]

    def _or_company_domain(self, Model):
        """Only records of the problem's company, plus shared records without a company."""
        if Model._name == 'res.users':
            return Domain('company_ids', 'in', self.company_id.ids)
        field = Model._fields.get('company_id')
        if field is not None and field.type == 'many2one' and field.store:
            return Domain('company_id', 'in', [False, self.company_id.id])
        return Domain.TRUE

    def _or_get_records(self, raise_if_empty=True, count=False):
        """Records of the problem's company, read with the current user's access rights."""
        self.ensure_one()
        Model = self._or_get_model()
        try:
            domain = Domain(self._or_eval_domain(self.domain)) & self._or_company_domain(Model)
            if count:
                return Model.search_count(domain)
            records = Model.search(domain, order='id')
        except (ValueError, KeyError, TypeError, SyntaxError, NameError) as e:
            raise UserError(self.env._("Invalid records filter: %s", e)) from e
        if raise_if_empty and not records:
            raise UserError(self.env._("No %(model)s record matches the problem filter.",
                                       model=self.model_id.name))
        return records

    def _or_get_resources(self):
        Model = self._or_get_model(self.assign_model_name)
        try:
            domain = Domain(self._or_eval_domain(self.assign_domain)) & self._or_company_domain(Model)
        except Exception as e:  # noqa: BLE001
            raise UserError(self.env._("Invalid resources filter: %s", e)) from e
        try:
            resources = Model.search(domain, order='id')
        except (ValueError, KeyError, TypeError) as e:
            raise UserError(self.env._("Invalid resources filter: %s", e)) from e
        if not resources:
            raise UserError(self.env._("No resource matches the resources filter."))
        return resources

    @api.model
    def _or_num(self, record, ir_field, default=0.0):
        """Numeric value of ``ir_field`` on ``record`` (False/None -> default)."""
        if not ir_field:
            return default
        value = record[ir_field.name]
        return float(value) if value not in (False, None) else default

    def _or_max_variables(self):
        return self._default_param('max_variables', 200000)

    def _or_sync_max_variables(self):
        return self._default_param('sync_max_variables', 2000)

    def _or_estimate_size(self):
        """Approximate number of solver variables, used to choose sync vs queued."""
        self.ensure_one()
        method = getattr(self, '_or_estimate_size_%s' % self.problem_type, None)
        count = self._or_get_records(raise_if_empty=False, count=True)
        if not count:
            raise UserError(self.env._("No %(model)s record matches the problem filter.",
                                       model=self.model_id.name))
        return method(count) if method else count

    def _or_estimate_size_assignment(self, count):
        return count * len(self._or_get_resources())

    def _or_check_size(self, size):
        limit = self._or_max_variables()
        if size > limit:
            raise UserError(self.env._(
                "This problem has about %(size)s variables, above the limit of %(limit)s. "
                "Narrow the records filter or raise the limit in Settings.",
                size=size, limit=limit))

    def _or_config_signature(self):
        """Hash of the configuration that decides where results are written."""
        self.ensure_one()
        values = {fname: self[fname].id for fname in self._or_signature_fields()}
        values['model'] = self.model_name
        return hashlib.sha1(json.dumps(values, sort_keys=True).encode()).hexdigest()

    def _or_signature_fields(self):
        return ['var_field_id', 'assign_field_id']

    def _or_server_time_budget(self):
        """Seconds a solve may use before the server kills the worker (None = no hard limit).

        Odoo kills a worker after ``limit_time_real`` (``limit_time_real_cron`` for scheduled
        actions) in multi-worker mode; a killed solve would leave the run stuck.
        """
        if not config.get('workers'):
            return None
        limit = config.get('limit_time_real') or 0
        if self.env.context.get('cron_id'):
            cron_limit = config.get('limit_time_real_cron')
            if cron_limit is not None and cron_limit >= 0:
                limit = cron_limit
        if not limit or limit <= 0:
            return None
        return max(5, int(limit * 0.6))

    def _or_effective_time_limit(self):
        limit = self.time_limit or 30
        budget = self._or_server_time_budget()
        return min(limit, max(1, budget // 2)) if budget else limit

    def _or_solver_kwargs(self):
        return {
            'time_limit': self._or_effective_time_limit(),
            'num_threads': self.num_workers or 1,
        }

    def _or_can_solve_now(self):
        """Solve inside the web request only when it surely ends before the request limit.

        A solve takes at most twice its time limit: the search itself, then (only when it finds
        no solution) the analysis that explains why.
        """
        max_seconds = self._default_param('sync_max_seconds', 60)
        budget = self._or_server_time_budget()
        if budget:
            max_seconds = min(max_seconds, budget)
        return 2 * (self.time_limit or 30) <= max_seconds

    def _or_auto_apply_refusal(self, run):
        """Why ``run`` must not be applied without a person (False when it may be)."""
        self.ensure_one()
        _ = self.env._
        if run.solver_status == 'optimal':
            return False
        if run.solver_status != 'feasible':
            status = dict(run._fields['solver_status']._description_selection(self.env))
            return _("the solver found no plan to apply (%s).", status.get(run.solver_status, '-'))
        method = getattr(self, '_or_auto_apply_refusal_%s' % self.problem_type, None)
        return method(run) if method else self._or_auto_apply_refusal_gap(run)

    def _or_auto_apply_refusal_gap(self, run):
        """A plan not proven best is applied only when it is within the accepted gap."""
        if self.mip_gap and run.gap <= self.mip_gap + 1e-9:
            return False
        return self.env._(
            "the plan was not proven to be the best in the time limit (gap %(gap)s%%, accepted "
            "gap %(accepted)s%%). Raise the time limit or the accepted gap.",
            gap=round(run.gap, 2), accepted=round(self.mip_gap, 2))

    # ------------------------------------------------------------------
    # Dispatch: templates implement _or_check_<type>, _or_solve_<type>,
    # _or_apply_<type> and _or_snapshot_<type>.
    # ------------------------------------------------------------------
    def _or_dispatch(self, prefix, *args):
        method = getattr(self, '%s_%s' % (prefix, self.problem_type), None)
        if method is None:
            raise UserError(self.env._("Problem type %s is not supported.", self.problem_type))
        return method(*args)

    def _or_check_config(self):
        self.ensure_one()
        return self._or_dispatch('_or_check')

    def _or_solve(self, run):
        self.ensure_one()
        self._or_check_config()
        return self._or_dispatch('_or_solve', run)

    def _or_apply(self, run, lines):
        self.ensure_one()
        return self._or_dispatch('_or_apply', run, lines)

    @api.model
    def _or_kpi(self, name, before, after, better='lower', unit='', has_baseline=True):
        return {'name': name, 'before': before if has_baseline else 0.0, 'after': after,
                'better': better, 'unit': unit or False, 'has_baseline': has_baseline}

    def _or_kpi_broken_plan(self, broken):
        """KPI line telling that the current plan breaks ``broken`` (list of limit names)."""
        _ = self.env._
        shown = ', '.join(dict.fromkeys(broken[:5])) + (' …' if len(broken) > 5 else '')
        kpi = self._or_kpi(_("Limits broken"), len(broken), 0, better='lower')
        kpi['note'] = _("The current plan breaks %(count)s limit(s) (%(names)s); the proposal respects "
                        "all of them.", count=len(broken), names=shown)
        return kpi

    @api.model
    def _or_write_grouped(self, Model, values_by_id):
        """Write ``{record id: vals}`` with one write per distinct vals (fewer recomputes)."""
        groups = {}
        for res_id, vals in values_by_id.items():
            if vals:
                groups.setdefault(tuple(sorted(vals.items())), []).append(res_id)
        for key, ids in groups.items():
            Model.browse(ids).write(dict(key))

    def _or_written_fields(self):
        """Names of the business fields Apply writes (kept for Undo)."""
        self.ensure_one()
        return [name for name in self._or_dispatch('_or_written_fields') if name]

    @api.model
    def _or_read_values(self, records, names):
        """{record id: {field: JSON-safe value}} of ``names`` (many2one as id, dates as text)."""
        result = {}
        for rec in records:
            values = {}
            for name in names:
                field = rec._fields[name]
                value = rec[name]
                if field.type == 'many2one':
                    value = value.id or False
                elif field.type in ('date', 'datetime'):
                    value = field.to_string(value) if value else False
                elif field.type in ('one2many', 'many2many'):
                    value = value.ids
                values[name] = value
            result[rec.id] = values
        return result

    def _or_written_fields_lp(self):
        return [self.var_field_id.name]

    def _or_written_fields_assignment(self):
        return [self.assign_field_id.name]

    def _or_snapshot(self, records):
        """Current values of the written fields: {record_id: str} for conflict detection."""
        self.ensure_one()
        return self._or_dispatch('_or_snapshot', records)

    # ------------------------------------------------------------------
    # LP / MIP template
    # ------------------------------------------------------------------
    def _or_check_lp(self):
        if not self.var_field_id:
            raise UserError(self.env._("Choose the decision field of problem %s.", self.name))
        self._check_writable_field(self.var_field_id)
        for line in self.constraint_ids.filtered('active'):
            line._or_check_config()

    def _or_lp_bounds(self, record):
        if self.var_type == 'binary':
            return 0.0, 1.0
        lb = self._or_num(record, self.lb_field_id, self.lb_value) if self.lb_field_id else self.lb_value
        if self.ub_infinite and not self.ub_field_id:
            ub = None
        elif self.ub_field_id:
            ub = self._or_num(record, self.ub_field_id, None)
        else:
            ub = self.ub_value
        return lb, ub

    def _or_lp_var_type(self):
        """Variable type actually solved: a whole-number field always gets whole numbers."""
        if self.var_field_id.ttype == 'integer' and self.var_type == 'continuous':
            return 'integer'
        return self.var_type

    def _or_lp_build(self, records):
        variables, objective, bad_bounds = [], {}, []
        cache = {}  # exchange rates and unit ratios, read once per solve
        var_type = self._or_lp_var_type()
        for record in records:
            lb, ub = self._or_lp_bounds(record)
            if ub is not None and lb is not None and lb > ub + linear.EPS:
                bad_bounds.append(self._or_record_label(record))
            variables.append({'key': record.id, 'lb': lb, 'ub': ub, 'type': var_type})
            objective[record.id] = self._or_value(record, self.objective_path, cache) if self.objective_path else 0.0
        if bad_bounds:
            raise UserError(self.env._(
                "Minimum is greater than maximum for: %s", ', '.join(bad_bounds[:10])))
        constraints, rows_meta, log = [], {}, []
        if var_type != self.var_type:
            log.append(self.env._("%s holds whole numbers, so the plan was solved in whole numbers.",
                                  self.var_field_id.field_description))
        for line in self.constraint_ids.filtered('active').sorted('sequence'):
            for row in line._or_build_rows(records, log, cache):
                constraints.append(row)
                rows_meta[row['key']] = row
        return variables, objective, constraints, rows_meta, log

    def _or_solve_lp(self, run):
        records = self._or_get_records()
        self._or_check_size(len(records))
        variables, objective, constraints, rows_meta, log = self._or_lp_build(records)
        kwargs = self._or_solver_kwargs()
        if self.mip_gap:
            kwargs['mip_gap'] = self.mip_gap / 100.0
        result = linear.solve_linear(variables, objective, constraints,
                                     maximize=self.objective_sense == 'max', **kwargs)
        fname = self.var_field_id.name
        snapshot = self._or_snapshot_lp(records)
        lines = []
        if result['status'] in linear.SOLUTION_STATUSES:
            for record in records:
                value = result['values'][record.id]
                lines.append({
                    'res_model': self.model_name,
                    'res_id': record.id,
                    'res_name': self._or_record_label(record),
                    'value_before': float(record[fname] or 0.0),
                    'value': value,
                    'reduced_cost': result['reduced_costs'].get(record.id, 0.0),
                    'objective_coef': objective[record.id],
                    'snapshot': snapshot[record.id],
                })
        constraint_lines = []
        for key, info in result['constraints'].items():
            meta = rows_meta[key]
            constraint_lines.append({
                'constraint_id': meta['line_id'],
                'name': meta['name'],
                'operator': meta['op'],
                'rhs': meta['rhs'],
                'activity': info['activity'],
                'slack': info['slack'],
                'dual_value': info['dual'],
            })
        kpis = []
        if lines:
            current = {line['res_id']: line['value_before'] for line in lines}
            broken = self._or_lp_broken_limits(variables, constraints, current)
            before = sum(line['objective_coef'] * line['value_before'] for line in lines)
            if broken:
                kpis.append(self._or_kpi_broken_plan(broken))
            kpis.append(self._or_kpi(self.env._("Goal value"), before, result['objective'],
                                     better='higher' if self.objective_sense == 'max' else 'lower',
                                     has_baseline=not broken))
        if result.get('degenerate'):
            log.append(self.env._(
                "Several sets of shadow prices fit this plan equally well; the ones shown are one valid "
                "set. Read them as a guide, not as exact prices."))
        conflicts = self.env['or.problem.constraint']
        if result['status'] == linear.INFEASIBLE:
            conflicts, analysis_log = self._or_lp_explain_infeasibility(
                variables, objective, constraints, rows_meta)
            log += analysis_log
        names = {record.id: self._or_record_label(record) for record in records}
        result.update({
            'lines': lines,
            'constraint_lines': constraint_lines,
            'conflict_ids': conflicts.ids,
            'log': log,
            'kpis': kpis,
            'inputs': {
                'goal': self.objective_sense,
                'records': [{'id': var['key'], 'name': names[var['key']], 'type': var['type'],
                             'min': var['lb'], 'max': var['ub'], 'goal_value': objective[var['key']]}
                            for var in variables],
                'limits': [{'name': row['name'], 'operator': row['op'], 'limit': row['rhs'],
                            'per_record': {str(key): coef for key, coef in row['coefs'].items() if coef}}
                           for row in constraints],
            },
        })
        return result

    def _or_lp_broken_limits(self, variables, constraints, values):
        """Names of the limits (and min/max) the given values break."""
        broken = []
        bounds_broken = 0
        for var in variables:
            value = values.get(var['key'], 0.0)
            lb = var.get('lb') if var['type'] != 'binary' else 0.0
            ub = var.get('ub') if var['type'] != 'binary' else 1.0
            if (lb is not None and value < lb - 1e-6) or (ub is not None and value > ub + 1e-6):
                bounds_broken += 1
        if bounds_broken:
            broken.append(self.env._("minimum/maximum of %s record(s)", bounds_broken))
        for row in constraints:
            activity = sum(coef * values.get(key, 0.0) for key, coef in row['coefs'].items())
            tolerance = 1e-6 * max(1.0, abs(row['rhs']))
            if ((row['op'] == '<=' and activity > row['rhs'] + tolerance)
                    or (row['op'] == '>=' and activity < row['rhs'] - tolerance)
                    or (row['op'] == '=' and abs(activity - row['rhs']) > tolerance)):
                broken.append(row['name'])
        return broken

    def _or_lp_explain_infeasibility(self, variables, objective, constraints, rows_meta):
        """Explain an infeasible program in business words, within one time limit.

        1. Elastic repair: the smallest change of the limits that makes the plan possible
           ("Plant 3: limit 18 -> 24 h"). If even that fails, the minimum/maximum are the cause.
        2. Then, with the time left, the limits whose removal alone makes the plan possible
           (each of them is part of the conflict).
        """
        _ = self.env._
        Constraint = self.env['or.problem.constraint']
        conflicts, log = Constraint, []
        kwargs = self._or_solver_kwargs()
        deadline = time.monotonic() + kwargs['time_limit']

        def time_left():
            return deadline - time.monotonic()

        if not constraints:
            log.append(_("Infeasible because of the variable bounds (minimum/maximum)."))
            return conflicts, log
        repair = linear.elastic_repair(variables, constraints, time_limit=max(time_left(), 1),
                                       num_threads=kwargs['num_threads'])
        if repair['status'] not in linear.SOLUTION_STATUSES:
            if repair['status'] == linear.INFEASIBLE:
                log.append(_("Infeasible because of the variable bounds (minimum/maximum)."))
            else:
                log.append(_("Infeasibility analysis stopped early (time limit)."))
            return conflicts, log
        changes = []
        repaired_lines = Constraint
        for key, change in repair['changes'].items():
            meta = rows_meta[key]
            line = Constraint.browse(meta['line_id'])
            repaired_lines |= line
            unit = (' %s' % line.rhs_unit) if line.rhs_unit else ''
            changes.append(_("%(limit)s: %(old)s → %(new)s%(unit)s",
                             limit=meta['name'], old=_or_round(meta['rhs']),
                             new=_or_round(meta['rhs'] + change), unit=unit))
        if changes:
            shown = changes[:10] + (['…'] if len(changes) > 10 else [])
            log.append(_("One way to make the plan possible, changing the limits as little as "
                         "possible: %s", '; '.join(shown)))

        line_ids = list(dict.fromkeys(meta['line_id'] for meta in rows_meta.values()))
        if len(line_ids) <= MAX_CONFLICT_ANALYSIS_LINES:
            for line_id in line_ids:
                if time_left() < 1:
                    log.append(_("Infeasibility analysis stopped early (time limit)."))
                    break
                subset = [c for c in constraints if rows_meta[c['key']]['line_id'] != line_id]
                result = linear.solve_linear(variables, {}, subset, time_limit=min(10, time_left()),
                                             num_threads=kwargs['num_threads'])
                if result['status'] in linear.SOLUTION_STATUSES:
                    conflicts |= Constraint.browse(line_id)
        if conflicts:
            log.append(_("Removing any one of these constraints makes the problem feasible: %s",
                         ', '.join(conflicts.mapped('name'))))
        else:
            conflicts = repaired_lines
            if len(conflicts) > 1:
                log.append(_("Several constraints conflict together; no single constraint explains it."))
        return conflicts, log

    def _or_snapshot_lp(self, records):
        fname = self.var_field_id.name
        return {rec.id: repr(round(float(rec[fname] or 0.0), 6)) for rec in records}

    def _or_apply_lp(self, run, lines):
        field = self.var_field_id
        Model = self._or_get_model()
        groups = {}
        for line in lines:
            if field.ttype == 'boolean':
                value = line.value > 0.5
            elif field.ttype == 'integer':
                value = int(round(line.value))
            else:
                value = line.value
            groups.setdefault(value, []).append(line.res_id)
        for value, ids in groups.items():
            Model.browse(ids).write({field.name: value})

    # ------------------------------------------------------------------
    # Assignment template
    # ------------------------------------------------------------------
    def _or_check_assignment(self):
        if not self.assign_field_id:
            raise UserError(self.env._("Choose the assigned field of problem %s.", self.name))
        self._check_writable_field(self.assign_field_id)
        if self.assign_cost_mode in ('resource', 'product') and not self.assign_resource_cost_field_id:
            raise UserError(self.env._("Choose the resource cost field."))
        if self.assign_cost_mode == 'product' and not self.assign_task_weight_field_id:
            raise UserError(self.env._("Choose the record weight field."))
        if bool(self.assign_task_match_field_id) != bool(self.assign_resource_match_field_id):
            raise UserError(self.env._("Choose both match fields, or none."))

    def _or_assignment_cost(self, task, resource):
        if self.assign_cost_mode == 'constant':
            return 1.0
        cost = self._or_num(resource, self.assign_resource_cost_field_id)
        if self.assign_cost_mode == 'product':
            cost *= self._or_num(task, self.assign_task_weight_field_id) * (self.assign_cost_factor or 1.0)
        return cost

    def _or_solve_assignment(self, run):
        tasks = self._or_get_records()
        resources = self._or_get_resources()
        self._or_check_size(len(tasks) * len(resources))
        maximize = self.objective_sense == 'max'
        costs, allowed = {}, set()
        match = self.assign_task_match_field_id and self.assign_resource_match_field_id
        for task in tasks:
            task_key = field_value_key(task[self.assign_task_match_field_id.name]) if match else None
            for resource in resources:
                cost = self._or_assignment_cost(task, resource)
                if match:
                    res_key = field_value_key(resource[self.assign_resource_match_field_id.name])
                    if task_key != res_key:
                        if self.assign_mismatch_policy == 'forbid':
                            continue
                        if self.assign_mismatch_policy == 'penalty':
                            cost += -self.assign_mismatch_penalty if maximize else self.assign_mismatch_penalty
                costs[(task.id, resource.id)] = cost
                allowed.add((task.id, resource.id))
        loads = {task.id: self._or_num(task, self.assign_task_load_field_id, 1.0)
                 if self.assign_task_load_field_id else 1.0 for task in tasks}
        capacities = {res.id: self._or_num(res, self.assign_capacity_field_id, 0.0)
                      if self.assign_capacity_field_id else 1.0 for res in resources}
        log = []
        orphans = [task.display_name for task in tasks
                   if not any((task.id, res.id) in allowed for res in resources)]
        if orphans:
            log.append(self.env._("No matching resource for: %s", ', '.join(orphans[:20])))
        penalty = self._or_unassigned_penalty(costs, len(tasks), maximize, log)
        result = linear.solve_assignment(
            tasks.ids, resources.ids, costs, loads, capacities, allowed=allowed,
            assign_all=self.assign_all, unassigned_penalty=penalty,
            maximize=maximize, **self._or_solver_kwargs())
        if result.get('exact_costs') is False:
            log.append(self.env._("Costs were rounded to 6 decimals for the solver."))
        fname = self.assign_field_id.name
        snapshot = self._or_snapshot_assignment(tasks)
        res_by_id = {res.id: res for res in resources}
        lines = []
        if result['status'] in linear.SOLUTION_STATUSES:
            for task in tasks:
                res_id = result['assignment'][task.id]
                lines.append({
                    'res_model': self.model_name,
                    'res_id': task.id,
                    'res_name': self._or_record_label(task),
                    'assigned_res_id': res_id or 0,
                    'assigned_name': res_by_id[res_id].display_name if res_id else False,
                    'assigned_before_name': task[fname].display_name or False,
                    'value_before': float(task[fname].id or 0),
                    'value': float(res_id or 0),
                    'objective_coef': costs.get((task.id, res_id), 0.0) if res_id else 0.0,
                    'snapshot': snapshot[task.id],
                })
        constraint_lines = []
        for res_id, info in result['capacity_usage'].items():
            constraint_lines.append({
                'name': self.env._("Capacity of %s", res_by_id[res_id].display_name),
                'operator': '<=',
                'rhs': capacities[res_id],
                'activity': info['activity'],
                'slack': info['slack'],
                'dual_value': info['dual'],
            })
        if result['status'] == linear.INFEASIBLE:
            total_load = sum(loads.values())
            total_cap = sum(capacities.values())
            log.append(self.env._(
                "Not every record can be assigned: total load %(load)s, total capacity %(cap)s. "
                "Add resources, raise capacities or untick 'Every Record Must Be Assigned'.",
                load=round(total_load, 2), cap=round(total_cap, 2)))
        unassigned = [line['res_name'] for line in lines if not line['assigned_res_id']]
        if unassigned:
            log.append(self.env._("Left unassigned: %s", ', '.join(unassigned[:20])))
        kpis = []
        if lines:
            current = {task.id: task[fname] for task in tasks}
            proposed = {task.id: res_by_id.get(result['assignment'][task.id]) for task in tasks}
            if self.assign_cost_mode != 'constant':
                with_current = [task for task in tasks if current[task.id]]
                before = sum(self._or_assignment_cost(task, current[task.id]) for task in with_current)
                after = sum(self._or_assignment_cost(task, proposed[task.id]) for task in tasks if proposed[task.id])
                comparable = len(with_current) == len(tasks)
                kpis.append(self._or_kpi(self.env._("Total value") if maximize else self.env._("Total cost"),
                                         before, after, better='higher' if maximize else 'lower',
                                         has_baseline=comparable))
            kpis.append(self._or_kpi(self.env._("Records assigned"),
                                     sum(1 for task in tasks if current[task.id]),
                                     sum(1 for task in tasks if proposed[task.id]), better='higher'))
        result.update({'lines': lines, 'constraint_lines': constraint_lines, 'log': log, 'kpis': kpis,
                       'inputs': {
                           'goal': self.objective_sense,
                           'records': [{'id': task.id, 'name': self._or_record_label(task), 'load': loads[task.id]}
                                       for task in tasks],
                           'resources': [{'id': res.id, 'name': res.display_name, 'capacity': capacities[res.id]}
                                         for res in resources],
                           'pair_costs': [{'record': task_id, 'resource': res_id, 'cost': cost}
                                          for (task_id, res_id), cost in costs.items()],
                           'every_record_assigned': self.assign_all, 'unassigned_penalty': penalty,
                       }})
        return result

    def _or_unassigned_penalty(self, costs, task_count, maximize, log):
        """Penalty of an unassigned record; 0 means automatic (always assign when possible)."""
        if self.assign_all or maximize:
            return self.assign_unassigned_penalty
        worst = max((abs(cost) for cost in costs.values()), default=0.0)
        if not self.assign_unassigned_penalty:
            # more than any change of total cost that one more assignment can cause
            return (2 * task_count + 1) * worst + 1.0
        if self.assign_unassigned_penalty <= worst:
            log.append(self.env._(
                "Leaving a record unassigned costs %(penalty)s, less than some assignments (up to "
                "%(cost)s): records may be left out on purpose. Set the Unassigned Penalty to 0 "
                "(automatic) to assign as many records as possible.",
                penalty=_or_round(self.assign_unassigned_penalty), cost=_or_round(worst)))
        return self.assign_unassigned_penalty

    def _or_snapshot_assignment(self, records):
        fname = self.assign_field_id.name
        return {rec.id: str(rec[fname].id or 0) for rec in records}

    def _or_apply_assignment(self, run, lines):
        Model = self._or_get_model()
        field = Model._fields[self.assign_field_id.name]
        groups = {}
        for line in lines:
            if not line.assigned_res_id and field.required:
                continue
            groups.setdefault(line.assigned_res_id or False, []).append(line.res_id)
        for res_id, ids in groups.items():
            Model.browse(ids).write({field.name: res_id})

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _or_new_run(self, trigger='manual', user=None):
        """Create a run in sudo: runs are not user-creatable (see or.run.create)."""
        self.ensure_one()
        self.check_access('read')
        if user and user != self.env.user and not (
                self.env.su or self.env.user.has_group('operations_research.group_or_manager')):
            raise AccessError(self.env._("Only an Optimization Manager can run a problem as another user."))
        run = self.env['or.run'].sudo().create({
            'problem_id': self.id,
            'trigger': trigger,
            'user_id': (user or self.env.user).id,
            'company_id': self.company_id.id,
        })
        return run.sudo(self.env.su)

    def action_run(self):
        """Solve now when small, otherwise queue in the background."""
        self.ensure_one()
        self._or_check_config()
        size = self._or_estimate_size()
        self._or_check_size(size)
        run = self._or_new_run()
        if size <= self._or_sync_max_variables() and self._or_can_solve_now():
            run._solve()
        else:
            run.action_queue()
        return run._get_form_action()

    def action_queue(self):
        self.ensure_one()
        self._or_check_config()
        run = self._or_new_run()
        run.action_queue()
        return run._get_form_action()

    def action_create_scenario(self):
        self.ensure_one()
        base = self.parent_id or self
        scenario = base.copy({
            'parent_id': base.id,
            'name': self.env._("%(name)s - Scenario %(number)s",
                               name=base.name, number=base.scenario_count + 1),
            'schedule_active': False,
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'or.problem',
            'res_id': scenario.id,
            'view_mode': 'form',
            'target': 'current',
        }

    def action_view_runs(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('operations_research.or_run_action')
        action['domain'] = [('problem_id', '=', self.id)]
        action['context'] = {'default_problem_id': self.id}
        return action

    def action_view_scenarios(self):
        self.ensure_one()
        base = self.parent_id or self
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._("Scenarios"),
            'res_model': 'or.problem',
            'view_mode': 'list,form',
            'domain': ['|', ('id', '=', base.id), ('parent_id', '=', base.id)],
            'context': {'active_test': False},
        }

    def action_compare_scenarios(self):
        self.ensure_one()
        base = self.parent_id or self
        action = self.env['ir.actions.act_window']._for_xml_id('operations_research.or_run_action')
        action.update({
            'name': self.env._("Scenario Comparison"),
            'domain': ['|', ('problem_id', '=', base.id), ('problem_id.parent_id', '=', base.id)],
            'context': {'search_default_group_problem': 1},
            'view_mode': 'list,graph,form',
        })
        return action

    def action_view_records(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': self.model_id.name,
            'res_model': self.model_name,
            'view_mode': 'list,form',
            'domain': self._or_eval_domain(self.domain),
        }

    # ------------------------------------------------------------------
    # Scheduled runs
    # ------------------------------------------------------------------
    def _or_next_date(self, from_date):
        delta = {
            'hours': relativedelta(hours=self.schedule_interval_number),
            'days': relativedelta(days=self.schedule_interval_number),
            'weeks': relativedelta(weeks=self.schedule_interval_number),
            'months': relativedelta(months=self.schedule_interval_number),
        }[self.schedule_interval_type or 'days']
        return from_date + delta

    @api.onchange('schedule_active')
    def _onchange_schedule_active(self):
        for problem in self:
            if problem.schedule_active and not problem.schedule_next_date:
                problem.schedule_next_date = fields.Datetime.now()

    @api.model
    def _cron_run_scheduled(self):
        now = fields.Datetime.now()
        problems = self.search([
            ('schedule_active', '=', True),
            ('schedule_next_date', '<=', now),
        ])
        runs = self.env['or.run']
        for problem in problems:
            user = problem.schedule_user_id or problem.create_uid
            next_date = problem.schedule_next_date or now
            while next_date <= now:
                next_date = problem._or_next_date(next_date)
            problem.schedule_next_date = next_date
            run = problem.sudo()._or_new_run(trigger='scheduled', user=user)
            run.sudo().auto_apply = problem.sudo().schedule_auto_apply
            runs |= run
        if runs:
            runs.action_queue()
        return runs
