"""Field insight: help the user pick the right field and fill the right data.

Three helpers used by the builder, the problem form and Check Setup:

* ``_or_path_problem``: a plain-words reason why a field path cannot be used as a number
  (shown the moment the field is picked, not after clicking Next).
* ``_or_preview_html``: a few real records with the value of each picked field, plus how
  many records are empty, so the user sees "Table = 300 SAR" instead of guessing.
* ``_or_path_units`` / ``_or_unit_checks``: which currencies or units of measure the values
  are in, so mixed units (kg and pieces, SAR and USD) are flagged before solving.
"""
from collections import Counter

from markupsafe import Markup, escape

from odoo import api, fields, models
from odoo.tools import format_date, format_datetime

NUMERIC_TYPES = ('float', 'integer', 'monetary')
UOM_FIELDS = ('product_uom_id', 'product_uom', 'uom_id')
QTY_WORDS = ('qty', 'quantity')
MONEY_WORDS = ('price', 'cost', 'amount', 'revenue')
PREVIEW_ROWS = 3
SCAN_LIMIT = 2000
# previews are computed each time a form opens: read a small sample only
PREVIEW_SCAN = 200
# spellings people use for the same unit, so "hours" and "h" do not raise a mismatch
UNIT_ALIASES = {
    'h': 'hours', 'hr': 'hours', 'hrs': 'hours', 'hour': 'hours', 'ساعة': 'hours', 'ساعات': 'hours',
    'min': 'minutes', 'mins': 'minutes', 'minute': 'minutes', 'دقيقة': 'minutes', 'دقائق': 'minutes',
    'kgs': 'kg', 'kilo': 'kg', 'kilos': 'kg', 'kilogram': 'kg', 'kilograms': 'kg', 'كيلو': 'kg', 'كجم': 'kg',
    'unit': 'units', 'units': 'units', 'pcs': 'units', 'pc': 'units', 'piece': 'units', 'pieces': 'units',
    'day': 'days', 'يوم': 'days', 'أيام': 'days',
}


def normalize_unit(unit):
    key = (unit or '').strip().lower().rstrip('.')
    return UNIT_ALIASES.get(key, key)


class OrProblem(models.Model):
    _inherit = 'or.problem'

    objective_preview = fields.Html(
        compute='_compute_or_previews', sanitize=False,
        help="A few real records with today's decision value and the goal value Odoo will use.")
    constraints_preview = fields.Html(
        compute='_compute_or_previews', sanitize=False,
        help="A few real records with the value each constraint reads.")

    @api.depends('problem_type', 'model_name', 'domain', 'var_field_id', 'objective_path',
                 'constraint_ids.coef_path', 'constraint_ids.coef_mode', 'constraint_ids.name')
    def _compute_or_previews(self):
        for problem in self:
            problem.objective_preview = problem.constraints_preview = False
            if problem.problem_type != 'lp' or not problem.model_name:
                continue
            specs = []
            if problem.var_field_id:
                specs.append((self.env._("Today: %s", problem.var_field_id.field_description),
                              problem.var_field_id.name))
            if problem.objective_path:
                specs.append((self.env._("Goal: %s", problem._or_path_label(problem.model_name, problem.objective_path)),
                              problem.objective_path))
            problem.objective_preview = problem._or_preview_html(problem.model_name, problem.domain, specs)
            lines = problem.constraint_ids.filtered(lambda line: line.coef_mode == 'field' and line.coef_path)
            problem.constraints_preview = problem._or_preview_html(
                problem.model_name, problem.domain, [(line.name, line.coef_path) for line in lines])

    @api.onchange('objective_path')
    def _onchange_objective_path_check(self):
        warning = self._or_path_warning(self.model_name, self.objective_path)
        if warning:
            self.objective_path = False
            return warning

    # ------------------------------------------------------------------ paths
    @api.model
    def _or_path_problem(self, model_name, path):
        """Why ``path`` cannot be summed as a number, in plain words; False when it can."""
        _ = self.env._
        if not path or not model_name or model_name not in self.env:
            return False
        Model = self.env[model_name]
        parts = path.split('.')
        for i, part in enumerate(parts):
            field = Model._fields.get(part)
            if field is None:
                return _("The field %(field)s does not exist on %(model)s.", field=part, model=Model._description)
            label = field._description_string(self.env)
            if i < len(parts) - 1:
                if field.type != 'many2one':
                    return _("“%(label)s” holds several records, so Odoo cannot read one number through it. "
                             "Pick a number on the record itself instead.", label=label)
                Model = self.env[field.comodel_name]
            elif field.type not in NUMERIC_TYPES:
                if field.type == 'many2one':
                    example = self._or_number_example(field.comodel_name, label)
                    return (_("“%(label)s” is a link to another record, not a number. Open it with the arrow "
                              "and pick a number inside it, for example %(example)s.", label=label, example=example)
                            if example else
                            _("“%(label)s” is a link to another record, not a number. Pick a number field "
                              "such as a price, a quantity or hours.", label=label))
                kind = dict(self.env['ir.model.fields']._fields['ttype']._description_selection(self.env)).get(
                    field.type, field.type)
                return _("“%(label)s” is a %(kind)s field, not a number. Pick a number field such as a price, "
                         "a quantity or hours.", label=label, kind=kind)
        return False

    @api.model
    def _or_number_example(self, model_name, link_label):
        """'Sales Team > Invoicing Target': a number reachable through a link, to show in hints."""
        Model = self.env[model_name]
        for name, field in Model._fields.items():
            if (field.type in NUMERIC_TYPES and field.store and not name.startswith(('message_', 'activity_'))
                    and name not in ('id', 'sequence', 'color')):
                return '%s > %s' % (link_label, field._description_string(self.env))
        return False

    @api.model
    def _or_path_label(self, model_name, path):
        if not path or model_name not in self.env:
            return path or ''
        Model, labels = self.env[model_name], []
        for part in path.split('.'):
            field = Model._fields.get(part)
            if field is None:
                return path
            labels.append(field._description_string(self.env))
            if field.relational:
                Model = self.env[field.comodel_name]
        return ' > '.join(labels)

    @api.model
    def _or_path_readable(self, model_name, path):
        """True when every step of ``path`` exists and only single links are followed."""
        Model = self.env[model_name]
        parts = path.split('.')
        for i, part in enumerate(parts):
            field = Model._fields.get(part)
            if field is None:
                return False
            if i < len(parts) - 1:
                if field.type != 'many2one':
                    return False
                Model = self.env[field.comodel_name]
        return True

    @api.model
    def _or_path_end(self, record, path):
        """(record holding the last field, that field) — (empty recordset, None) if a link is empty."""
        holder = record
        parts = path.split('.')
        for part in parts[:-1]:
            holder = holder[part]
            if not holder:
                return holder, None
        return holder, holder._fields.get(parts[-1])

    # ------------------------------------------------------------------ units
    @api.model
    def _or_unit_of(self, holder, field):
        """Name of the currency / unit of measure of ``field`` on ``holder``, or ''."""
        if not holder or field is None:
            return ''
        if field.type == 'monetary':
            try:
                currency_field = field.get_currency_field(holder)
            except (AttributeError, TypeError):
                currency_field = getattr(field, 'currency_field', None) or 'currency_id'
            currency = holder[currency_field] if currency_field in holder._fields else False
            return currency.name if currency else ''
        currency = holder._fields.get('currency_id')
        if (field.type == 'float' and any(word in field.name for word in MONEY_WORDS) and currency is not None
                and currency.type == 'many2one' and currency.comodel_name == 'res.currency'):
            return holder.currency_id.name or ''
        if any(word in field.name for word in QTY_WORDS):
            for uom_field in UOM_FIELDS:
                comodel = holder._fields.get(uom_field)
                if comodel is not None and comodel.type == 'many2one' and comodel.comodel_name == 'uom.uom':
                    return holder[uom_field].name or ''
        return ''

    @api.model
    def _or_path_units(self, records, path):
        """Counter of the currencies / units the values of ``path`` are expressed in."""
        units = Counter()
        if not path:
            return units
        for record in records[:SCAN_LIMIT]:
            holder, field = self._or_path_end(record, path)
            unit = self._or_unit_of(holder, field)
            if unit:
                units[unit] += 1
        return units

    @api.model
    def _or_unit_guess(self, model_name, path):
        """Best guess of the unit a limit on ``path`` is counted in (for the Unit column)."""
        if not path or model_name not in self.env or self._or_path_problem(model_name, path):
            return ''
        record = self.env[model_name].search([], limit=1)
        if record:
            holder, field = self._or_path_end(record, path)
            unit = self._or_unit_of(holder, field)
            if unit:
                return unit
        field_name = path.split('.')[-1]
        Model = self.env[model_name]
        for part in path.split('.')[:-1]:
            Model = self.env[Model._fields[part].comodel_name]
        field = Model._fields.get(field_name)
        if field is not None and field.type == 'monetary':
            return self.env.company.currency_id.name
        name = field_name.lower()
        if 'minute' in name or name == 'duration_expected':
            return self.env._("minutes")
        if 'hour' in name or 'duration' in name:
            return self.env._("hours")
        if 'weight' in name:
            template = self.env.get('product.template')
            if template is not None and hasattr(template, '_get_weight_uom_name_from_ir_config_parameter'):
                return template._get_weight_uom_name_from_ir_config_parameter()
            return 'kg'
        if 'volume' in name:
            template = self.env.get('product.template')
            if template is not None and hasattr(template, '_get_volume_uom_name_from_ir_config_parameter'):
                return template._get_volume_uom_name_from_ir_config_parameter()
            return 'm³'
        return ''

    def _or_unit_checks(self, records, path, what, limit_unit=None, model_name=None, converted=False):
        """Check Setup messages (level, text) for mixed units or a limit in another unit.

        ``converted``: the solver converts money to the company currency (LP values), so other
        currencies are good to know, not a problem.
        """
        _ = self.env._
        units = self._or_path_units(records, path)
        checks = []
        label = self._or_path_label(model_name or self.model_name, path)
        if converted and units:
            company_currency = self.company_id.currency_id.name
            currencies = set(self.env['res.currency'].with_context(active_test=False).search(
                [('name', 'in', list(units))]).mapped('name'))
            foreign = sorted(name for name in currencies if name != company_currency)
            if foreign:
                checks.append(('info', _(
                    "%(what)s: amounts in %(currencies)s are converted to %(company)s at today's rate.",
                    what=what, currencies=', '.join(foreign), company=company_currency)))
            if currencies:
                units = Counter({unit: count for unit, count in units.items() if unit not in currencies})
                units[company_currency] = 1
        if len(units) > 1:
            listed = ', '.join('%s (%s)' % (unit, count) for unit, count in units.most_common())
            checks.append(('warning', _(
                "%(what)s adds up %(label)s in different units: %(units)s. Odoo adds the numbers as they are, "
                "so 1 %(first)s counts the same as 1 %(second)s. Filter the records to one unit, or use a "
                "field that is already converted.", what=what, label=label, units=listed,
                first=units.most_common()[0][0], second=units.most_common()[1][0])))
        value_unit = next(iter(units)) if len(units) == 1 else (
            '' if units else self._or_unit_guess(model_name or self.model_name, path))
        if limit_unit and value_unit:
            if normalize_unit(value_unit) != normalize_unit(limit_unit):
                checks.append(('warning', _(
                    "%(what)s: each record uses %(label)s in %(value)s, but the limit is written in %(limit)s. "
                    "Write the limit in %(value)s too.", what=what, label=label, value=value_unit,
                    limit=limit_unit)))
        return checks

    # ------------------------------------------------------------------ preview
    @api.model
    def _or_format_value(self, holder, field):
        if not holder or field is None:
            return None
        value = holder[field.name]
        if field.type in NUMERIC_TYPES:
            if value in (False, None):
                return None
            text = '{:,.0f}'.format(value) if float(value) == int(value) else '{:,.2f}'.format(value)
            unit = self._or_unit_of(holder, field)
            return '%s %s' % (text, unit) if unit else text
        if field.type == 'many2one':
            return value.display_name if value else None
        if field.type in ('one2many', 'many2many'):
            return ', '.join(value[:3].mapped('display_name')) if value else None
        if field.type == 'date':
            return format_date(self.env, value) if value else None
        if field.type == 'datetime':
            return format_datetime(self.env, value) if value else None
        if field.type == 'boolean':
            return self.env._("Yes") if value else self.env._("No")
        if field.type == 'selection':
            return dict(field._description_selection(self.env)).get(value) if value else None
        return str(value) if value not in (False, None) else None

    @api.model
    def _or_preview_html(self, model_name, domain, specs, title=None):
        """Small table of real records and the value of each spec ``(label, path)``.

        Below it, one line per spec: how many records are empty or 0 and whether units are mixed.
        Never raises: a broken filter or path simply gives no preview.
        """
        _ = self.env._
        specs = [(label, path) for label, path in specs if path]
        if not specs or not model_name or model_name not in self.env:
            return False
        Model = self.env[model_name]
        try:
            search_domain = self._or_eval_domain(domain or '[]')
            records = Model.search(search_domain, limit=PREVIEW_SCAN)
            total = len(records) if len(records) < PREVIEW_SCAN else Model.search_count(search_domain)
        except Exception:  # noqa: BLE001 - a preview must never block typing
            return False
        if not records:
            return Markup('<div class="o_or_preview text-muted small">%s</div>') % _(
                "No record matches the filter yet, so there is nothing to preview.")
        valid = [(label, path) for label, path in specs if self._or_path_readable(model_name, path)]
        if not valid:
            return False
        def header(label, path):
            text = label or self._or_path_label(model_name, path)
            if not self._or_path_units(records[:20], path):
                unit = self._or_unit_guess(model_name, path)
                if unit:
                    text = '%s (%s)' % (text, unit)
            return text

        head = Markup('').join(Markup('<th>%s</th>') % header(label, path) for label, path in valid)
        rows = Markup('')
        for record in records[:PREVIEW_ROWS]:
            cells = Markup('')
            for _label, path in valid:
                try:
                    text = self._or_format_value(*self._or_path_end(record, path))
                except Exception:  # noqa: BLE001
                    text = None
                cells += (Markup('<td>%s</td>') % text if text is not None
                          else Markup('<td class="text-warning">%s</td>') % _("empty"))
            rows += Markup('<tr><td class="text-muted">%s</td>%s</tr>') % (self._or_record_label(record), cells)
        notes = Markup('')
        for label, path in valid:
            name = label or self._or_path_label(model_name, path)
            empty = 0
            for record in records:
                holder, field = self._or_path_end(record, path)
                value = holder[field.name] if holder and field is not None else False
                if value in (False, None, 0, 0.0) or (hasattr(value, '_name') and not value):
                    empty += 1
            if empty:
                notes += Markup('<li class="text-warning">%s</li>') % _(
                    "%(name)s: %(empty)s of %(total)s record(s) are empty or 0.", name=name, empty=empty,
                    total=len(records))
            units = self._or_path_units(records, path)
            if len(units) > 1:
                notes += Markup('<li class="text-danger">%s</li>') % _(
                    "%(name)s mixes units: %(units)s. They will be added as plain numbers.", name=name,
                    units=', '.join('%s (%s)' % item for item in units.most_common()))
        if not notes:
            notes = Markup('<li class="text-success">%s</li>') % _(
                "All %s record(s) have a value.", len(records))
        caption = title or _("What Odoo reads (first %(rows)s of %(total)s records)",
                             rows=min(PREVIEW_ROWS, len(records)), total=total)
        return Markup(
            '<div class="o_or_preview">'
            '<div class="small fw-bold mb-1">%s</div>'
            '<table class="table table-sm table-bordered mb-1 small"><thead><tr><th>%s</th>%s</tr></thead>'
            '<tbody>%s</tbody></table><ul class="small mb-0 ps-3">%s</ul></div>'
        ) % (caption, self.env['ir.model']._get(model_name).name or Model._description, head, rows, notes)

    @api.model
    def _or_record_label(self, record):
        """A readable name even for records whose display name is empty (e.g. some order lines)."""
        name = record.display_name
        if name and name != 'False':
            return name
        # e.g. a purchase line without description: "P00001 · Monitor 27\""
        parts = []
        for fname in ('order_id', 'product_id', 'name', 'partner_id'):
            field = record._fields.get(fname)
            if field is not None and record[fname] and len(parts) < 2:
                value = record[fname]
                text = value.display_name if hasattr(value, 'display_name') else str(value)
                if text and text not in parts:
                    parts.append(text)
        return ' · '.join(parts) or '%s #%s' % (record._description, record.id)

    @api.model
    def _or_path_warning(self, model_name, path):
        """Onchange result: a warning dialog when ``path`` is not a usable number, else False."""
        message = self._or_path_problem(model_name, path)
        if not message:
            return False
        return {'warning': {'title': self.env._("Pick a number"), 'message': message}}
