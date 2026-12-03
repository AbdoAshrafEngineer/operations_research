from odoo.exceptions import ValidationError
from odoo.tests import Form, tagged

from .common import OrCase


@tagged('post_install', '-at_install', 'operations_research')
class TestFieldInsight(OrCase):
    """Picking the right field: plain-words errors, value previews, unit checks."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.items = cls.Item.create([
            {'x_name': 'Table', 'x_price': 300, 'x_hours': 2, 'x_machine_id': cls.m1.id},
            {'x_name': 'Chair', 'x_price': 200, 'x_hours': 1, 'x_machine_id': cls.m2.id},
            {'x_name': 'Stool', 'x_price': 0, 'x_hours': 1},
        ])
        cls.Problem = cls.env['or.problem']

    def test_path_problem_plain_words(self):
        P = self.Problem
        self.assertFalse(P._or_path_problem('x_or_item', 'x_price'))
        self.assertFalse(P._or_path_problem('x_or_item', 'x_machine_id.x_capacity'))
        link = P._or_path_problem('x_or_item', 'x_machine_id')
        self.assertIn('link to another record', link)
        self.assertIn('Machine >', link, "the message suggests a number inside the link")
        self.assertIn('not a number', P._or_path_problem('x_or_item', 'x_name'))
        self.assertIn('several records', P._or_path_problem('x_or_item', 'x_pred_ids.x_price'))
        self.assertIn('does not exist', P._or_path_problem('x_or_item', 'x_nope'))

    def test_constraint_rejects_link_with_friendly_message(self):
        with self.assertRaisesRegex(ValidationError, 'link to another record'):
            self.lp(self.items, [{'name': 'Bad', 'coef_mode': 'field', 'coef_path': 'x_machine_id', 'rhs_value': 5}])

    def test_onchange_warns_and_clears(self):
        problem = self.lp(self.items)
        with Form(self.env['or.problem.constraint'].with_context(default_problem_id=problem.id)) as form:
            form.name = 'Hours'
            form.coef_path = 'x_machine_id'
            self.assertFalse(form.coef_path, "a link is cleared at once")
            form.coef_path = 'x_hours'
            self.assertEqual(form.rhs_unit, 'hours', "the unit is guessed from the field")
            form.rhs_value = 40

    def test_preview_shows_real_values_and_empties(self):
        problem = self.lp(self.items, [{'name': 'Hours', 'coef_mode': 'field', 'coef_path': 'x_hours',
                                        'rhs_value': 10, 'rhs_unit': 'hours'}])
        html = str(problem.objective_preview)
        self.assertIn('Table', html)
        self.assertIn('300', html)
        self.assertIn('1 of 3', html, "Stool has no price: the preview says so")
        self.assertIn('Hours', str(problem.constraints_preview))
        self.assertIn('2', str(problem.constraint_ids.coef_preview))
        self.assertIn('hours', problem.constraint_ids.summary)

    def test_builder_previews(self):
        builder = self.env['or.problem.builder'].with_user(self.designer).create({
            'question': 'lp', 'model_id': self.item_model.id,
            'domain': "[('id', 'in', %s)]" % self.items.ids,
            'decide_number_id': self.field('x_qty').id, 'goal_path': 'x_price',
            'limit_ids': [(0, 0, {'name': 'Hours', 'coef_path': 'x_hours', 'rhs_value': 10, 'rhs_unit': 'h'})],
        })
        self.assertIn('Chair', str(builder.goal_preview))
        self.assertIn('Hours', str(builder.limits_preview))
        self.assertIn('10 h', str(builder.summary))
        problem = self.env['or.problem'].browse(builder.action_create()['res_id'])
        self.assertEqual(problem.constraint_ids.rhs_unit, 'h')

    def test_unit_mismatch_in_check_setup(self):
        P = self.Problem
        self.assertEqual(P._or_unit_checks(self.items, 'x_price', 'Goal'), [], "no unit, no warning")
        problem = self.lp(self.items, [{'name': 'Hours', 'coef_mode': 'field', 'coef_path': 'x_hours',
                                        'rhs_value': 10, 'rhs_unit': 'hours'}])
        # hours vs h are the same unit; minutes vs hours are not
        problem.constraint_ids.rhs_unit = 'h'
        self.assertFalse(problem._or_unit_checks(self.items, 'x_hours', 'Hours', limit_unit='h'))

    def test_mixed_currencies_converted(self):
        Fields = self.env['ir.model.fields']
        Fields.create({'model_id': self.item_model.id, 'name': 'x_currency_id', 'ttype': 'many2one',
                       'relation': 'res.currency', 'field_description': 'Currency'})
        Fields.create({'model_id': self.item_model.id, 'name': 'x_amount', 'ttype': 'monetary',
                       'currency_field': 'x_currency_id', 'field_description': 'Amount'})
        usd, eur = self.env.ref('base.USD'), self.env.ref('base.EUR')
        eur.active = True
        items = self.env['x_or_item'].create([{'x_name': 'A', 'x_amount': 10, 'x_currency_id': usd.id},
                                  {'x_name': 'B', 'x_amount': 20, 'x_currency_id': eur.id}])
        problem = self.lp(items, objective_field_id=False, objective_path='x_amount',
                          constraint_ids=[(0, 0, {'name': 'Cap', 'coef_mode': 'one', 'rhs_value': 5})])
        checks = problem._or_setup_checks()
        # the solver converts every amount to the company currency: said once, not flagged as a mix
        self.assertFalse([msg for level, msg in checks if level == 'warning' and 'different units' in msg], checks)
        self.assertTrue(any(level == 'info' and 'are converted to' in msg for level, msg in checks), checks)
        # the raw preview of the field still shows the values as stored, in both currencies
        self.assertIn('mixes units', str(problem.objective_preview))

    def test_limit_unit_differs_from_record_unit(self):
        Fields = self.env['ir.model.fields']
        Fields.create({'model_id': self.item_model.id, 'name': 'x_currency_id', 'ttype': 'many2one',
                       'relation': 'res.currency', 'field_description': 'Currency'})
        Fields.create({'model_id': self.item_model.id, 'name': 'x_amount', 'ttype': 'monetary',
                       'currency_field': 'x_currency_id', 'field_description': 'Amount'})
        usd = self.env.ref('base.USD')
        items = self.env['x_or_item'].create([{'x_name': 'A', 'x_amount': 10, 'x_currency_id': usd.id, 'x_price': 1}])
        problem = self.lp(items, [{'name': 'Budget', 'coef_mode': 'field', 'coef_path': 'x_amount',
                                   'rhs_value': 100, 'rhs_unit': 'tins'}])
        messages = [msg for level, msg in problem._or_setup_checks() if level == 'warning']
        self.assertTrue(any('limit is written in tins' in msg for msg in messages), messages)
