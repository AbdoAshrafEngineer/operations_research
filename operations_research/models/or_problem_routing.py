from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..tools import linear

from ..tools import routing


class OrProblem(models.Model):
    _inherit = 'or.problem'

    problem_type = fields.Selection(selection_add=[('routing', 'Vehicle Routing')],
                                    ondelete={'routing': 'cascade'})
    route_location_mode = fields.Selection(
        [('partner', 'Contact field (uses its geolocation)'), ('fields', 'Latitude / longitude fields')],
        string='Stop Location', default='partner', required=True)
    route_partner_field_id = fields.Many2one(
        'ir.model.fields', string='Contact Field', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', '=', 'many2one'), ('relation', '=', 'res.partner')]")
    route_lat_field_id = fields.Many2one(
        'ir.model.fields', string='Latitude Field', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', '=', 'float')]")
    route_lng_field_id = fields.Many2one(
        'ir.model.fields', string='Longitude Field', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', '=', 'float')]")
    route_depot_id = fields.Many2one('res.partner', string='Depot', ondelete='restrict',
                                     help="Start and end of every route. Needs a geolocation.")
    route_vehicle_ids = fields.One2many('or.routing.vehicle', 'problem_id', string='Vehicles', copy=True)
    route_demand_field_id = fields.Many2one(
        'ir.model.fields', string='Demand Field', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('float', 'integer', 'monetary'))]")
    route_service_field_id = fields.Many2one(
        'ir.model.fields', string='Service Time Field (min)', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('float', 'integer'))]")
    route_tw_start_field_id = fields.Many2one(
        'ir.model.fields', string='Window Start Field', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', '=', 'datetime')]")
    route_tw_end_field_id = fields.Many2one(
        'ir.model.fields', string='Window End Field', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', '=', 'datetime')]")
    route_departure_mode = fields.Selection(
        [('now', 'When solving'), ('fixed', 'Fixed date')], string='Departure', default='now',
        required=True)
    route_departure_date = fields.Datetime(string='Departure Date')
    route_speed_kmh = fields.Float(
        string='Average Speed (km/h)',
        default=lambda self: float(self.env['ir.config_parameter'].sudo().get_param('operations_research.speed_kmh') or 40))
    route_road_factor = fields.Float(
        string='Road Factor',
        default=lambda self: float(self.env['ir.config_parameter'].sudo().get_param('operations_research.road_factor') or 1.3))
    route_allow_drop = fields.Boolean(string='Allow Skipping Stops',
                                      help="When capacity or time is short, skip stops instead of failing.")
    route_drop_penalty_km = fields.Float(string='Skip Penalty (km)', default=1000.0,
                                         help="A skipped stop costs as much as driving this many km.")
    route_balance = fields.Boolean(
        string='Balance Routes',
        help="Make the longest route as short as possible first (each km of the longest route counts "
             "100 times a km of the total), then the shortest total.")
    route_vehicle_field_id = fields.Many2one(
        'ir.model.fields', string='Write Vehicle To', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', '=', 'many2one')]")
    route_sequence_field_id = fields.Many2one(
        'ir.model.fields', string='Write Stop Order To', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', '=', 'integer')]")
    route_eta_field_id = fields.Many2one(
        'ir.model.fields', string='Write Arrival Time To', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', '=', 'datetime')]")

    _route_speed_positive = models.Constraint('CHECK(route_speed_kmh IS NULL OR route_speed_kmh > 0)',
                                              'The average speed must be positive.')
    _route_factor_valid = models.Constraint('CHECK(route_road_factor IS NULL OR route_road_factor >= 1)',
                                            'The road factor must be at least 1.')

    @api.constrains('route_allow_drop', 'route_drop_penalty_km')
    def _check_route_drop_penalty(self):
        for problem in self:
            if problem.route_allow_drop and problem.route_drop_penalty_km <= 0:
                raise ValidationError(self.env._(
                    "The skip penalty must be more than 0 km: otherwise skipping every stop costs nothing "
                    "and the plan would serve no one."))

    def _or_model_field_names(self):
        return super()._or_model_field_names() + [
            'route_partner_field_id', 'route_lat_field_id', 'route_lng_field_id',
            'route_demand_field_id', 'route_service_field_id', 'route_tw_start_field_id',
            'route_tw_end_field_id', 'route_vehicle_field_id', 'route_sequence_field_id',
            'route_eta_field_id']

    def _or_signature_fields(self):
        return super()._or_signature_fields() + [
            'route_vehicle_field_id', 'route_sequence_field_id', 'route_eta_field_id']

    @api.constrains('route_vehicle_field_id', 'route_sequence_field_id', 'route_eta_field_id')
    def _check_route_write_fields(self):
        for problem in self:
            for field in (problem.route_vehicle_field_id, problem.route_sequence_field_id,
                          problem.route_eta_field_id):
                if field:
                    problem._check_writable_field(field)
            problem.route_vehicle_ids._check_target_ref()

    # Above this many stops the route search improves its plan until the time limit, so it always
    # uses the whole time limit: such problems are solved in the background.
    ROUTING_SYNC_MAX_STOPS = 10

    def _or_can_solve_now(self):
        if self.problem_type == 'routing' and self.record_count > self.ROUTING_SYNC_MAX_STOPS:
            return False
        return super()._or_can_solve_now()

    def _or_auto_apply_refusal_routing(self, run):
        # the route search never proves a plan is the best; it returns the best plan found in
        # the time limit, which is what a person would apply too
        return False

    def _or_estimate_size_routing(self, count):
        return count * max(len(self.route_vehicle_ids.filtered('active')), 1)

    def _or_check_routing(self):
        if self.route_location_mode == 'partner' and not self.route_partner_field_id:
            raise UserError(self.env._("Choose the contact field giving each stop's location."))
        if self.route_location_mode == 'fields' and not (self.route_lat_field_id and self.route_lng_field_id):
            raise UserError(self.env._("Choose the latitude and longitude fields."))
        if not self.route_depot_id:
            raise UserError(self.env._("Choose the depot."))
        if not self.route_vehicle_ids.filtered('active'):
            raise UserError(self.env._("Add at least one vehicle."))
        if not (self.route_vehicle_field_id or self.route_sequence_field_id or self.route_eta_field_id):
            raise UserError(self.env._("Choose at least one field to write the routes to "
                                       "(vehicle, stop order or arrival time)."))
        if self.route_vehicle_field_id and any(not v.target_ref for v in self.route_vehicle_ids.filtered('active')):
            raise UserError(self.env._(
                "Link every vehicle to a record to write the vehicle field: in the Vehicles tab, choose "
                "who each vehicle is (for example the driver), because that is what will be written "
                "on the records."))
        if self.route_departure_mode == 'fixed' and not self.route_departure_date:
            raise UserError(self.env._("Choose the departure date."))

    @staticmethod
    def _or_has_location(lat, lng):
        return lat is not None and lng is not None and not (lat == 0 and lng == 0)

    def _or_route_location(self, record):
        if self.route_location_mode == 'partner':
            partner = record[self.route_partner_field_id.name]
            return partner.partner_latitude, partner.partner_longitude
        return record[self.route_lat_field_id.name], record[self.route_lng_field_id.name]

    def _or_route_departure(self):
        return (self.route_departure_date if self.route_departure_mode == 'fixed'
                else fields.Datetime.now()).replace(microsecond=0)

    def _or_route_build_stops(self, records, departure):
        """Solver stops for ``records``; also used by Check Setup."""
        stops, missing, log = [], [], []
        for rec in records:
            lat, lng = self._or_route_location(rec)
            if not self._or_has_location(lat, lng):
                label = rec.display_name
                if self.route_location_mode == 'partner':
                    partner = rec[self.route_partner_field_id.name]
                    if not partner:
                        label = self.env._("%s (no contact)", label)
                    elif partner.display_name != label:
                        label = '%s (%s)' % (label, partner.display_name)
                missing.append(label)
                continue
            stop = {'key': rec.id, 'lat': lat, 'lng': lng,
                    'demand': self._or_num(rec, self.route_demand_field_id, 0.0),
                    'service': self._or_num(rec, self.route_service_field_id, 0.0) * 60,
                    'tw_start': None, 'tw_end': None}
            for key, field in (('tw_start', self.route_tw_start_field_id),
                               ('tw_end', self.route_tw_end_field_id)):
                if field and rec[field.name]:
                    stop[key] = int((rec[field.name] - departure).total_seconds())
            if stop['tw_end'] is not None and stop['tw_end'] < 0:
                log.append(self.env._("%s: delivery window already closed at departure.", rec.display_name))
            stops.append(stop)
        return stops, missing, log

    def _or_route_check_stops(self, stops, vehicles, names, log):
        """Explain in business words what would make the routing impossible, before solving."""
        negative = [names[s['key']] for s in stops if s['demand'] < 0]
        if negative:
            raise UserError(self.env._(
                "The load cannot be negative for: %s. Pickups and deliveries on the same route "
                "are not supported; plan them as separate problems.", ', '.join(negative[:10])))
        bad_windows = [names[s['key']] for s in stops if s['tw_start'] is not None
                       and s['tw_end'] is not None and s['tw_end'] < s['tw_start']]
        if bad_windows:
            raise UserError(self.env._(
                "The delivery window ends before it starts for: %s.", ', '.join(bad_windows[:10])))
        if any(not v.capacity for v in vehicles):
            return  # at least one vehicle has no capacity limit
        biggest = max(vehicles.mapped('capacity'))
        too_big = [names[s['key']] for s in stops if s['demand'] > biggest + 1e-9]
        total = sum(s['demand'] for s in stops)
        capacity = sum(vehicles.mapped('capacity'))
        if too_big:
            message = self.env._(
                "These stops need more than the biggest vehicle carries (%(cap)s): %(names)s.",
                cap=round(biggest, 3), names=', '.join(too_big[:10]))
            if not self.route_allow_drop:
                raise UserError(message + ' ' + self.env._(
                    "Split the order, add a bigger vehicle or allow skipping stops."))
            log.append(message)
        if total > capacity + 1e-9:
            message = self.env._(
                "Total load %(load)s is more than all vehicles together carry (%(cap)s).",
                load=round(total, 3), cap=round(capacity, 3))
            if not self.route_allow_drop:
                raise UserError(message + ' ' + self.env._(
                    "Add vehicles, raise capacities or allow skipping stops."))
            log.append(message)

    def _or_solve_routing(self, run):
        records = self._or_get_records()
        vehicles = self.route_vehicle_ids.filtered('active')
        self._or_check_size(len(records) * len(vehicles))
        depot = self.route_depot_id
        if not self._or_has_location(depot.partner_latitude, depot.partner_longitude):
            raise UserError(self.env._("The depot %s has no geolocation.", depot.display_name))
        departure = self._or_route_departure()
        stops, missing, log = self._or_route_build_stops(records, departure)
        if missing:
            raise UserError(self.env._(
                "No geolocation for: %s. Geolocate the contacts (latitude/longitude) first.",
                ', '.join(missing[:10])))
        names = {rec.id: rec.display_name for rec in records}
        self._or_route_check_stops(stops, vehicles, names, log)
        # a stop whose delivery window closed before departure can never be served
        closed = [s['key'] for s in stops if s['tw_end'] is not None and s['tw_end'] < 0]
        if closed and not self.route_allow_drop:
            raise UserError(self.env._(
                "The delivery window was already closed at departure for: %s. Move the window, choose an "
                "earlier departure, or allow skipping stops.", ', '.join(names[key] for key in closed[:10])))
        stops = [s for s in stops if s['key'] not in closed]
        vehicle_data = [{'key': v.id, 'capacity': v.capacity, 'max_distance_m': int(v.max_distance_km * 1000),
                         'max_time_s': int(v.max_hours * 3600)} for v in vehicles]
        home = (depot.partner_latitude, depot.partner_longitude)
        matrices = self._or_route_road_matrices([home] + [(s['lat'], s['lng']) for s in stops], log)
        result = routing.solve_vrp(
            (depot.partner_latitude, depot.partner_longitude), stops, vehicle_data,
            road_factor=self.route_road_factor or 1.3, speed_kmh=self.route_speed_kmh or 40.0,
            allow_drop=self.route_allow_drop, drop_penalty=int(self.route_drop_penalty_km * 1000),
            balance=self.route_balance, time_limit=self._or_effective_time_limit(),
            use_time=bool(self.route_eta_field_id), matrices=matrices)
        snapshot = self._or_snapshot_routing(records)
        by_id = {rec.id: rec for rec in records}
        lines = []
        if result['status'] in linear.SOLUTION_STATUSES:
            result['dropped'] = result['dropped'] + closed
            vehicle_by_id = {v.id: v for v in vehicles}
            for vehicle_id, route in result['routes'].items():
                vehicle = vehicle_by_id[vehicle_id]
                for sequence, rec_id in enumerate(route, 1):
                    rec = by_id[rec_id]
                    lines.append(self._or_route_line(rec, snapshot, vehicle, sequence,
                                                     departure + timedelta(seconds=result['eta'][rec_id]),
                                                     result['leg_km'][rec_id]))
            for rec_id in result['dropped']:
                lines.append(self._or_route_line(by_id[rec_id], snapshot, None, 0, False, 0.0))
            if result['dropped']:
                log.append(self.env._("Skipped stops: %s", ', '.join(
                    by_id[r].display_name for r in result['dropped'][:20])))
            for vehicle_id, km in result['vehicle_km'].items():
                log.append(self.env._("%(vehicle)s: %(stops)s stop(s), %(km)s km",
                                      vehicle=vehicle_by_id[vehicle_id].name,
                                      stops=len(result['routes'][vehicle_id]), km=round(km, 1)))
        elif result['status'] in (linear.INFEASIBLE, linear.NOT_SOLVED):
            log.append(self.env._("No route plan fits the capacities, distances and time windows. "
                                  "Add vehicles, relax windows, or allow skipping stops."))
            if not self.route_allow_drop and stops:
                # diagnosis: let the solver skip stops at a very high price; the skipped ones
                # are the stops that cannot be served together with the others
                probe = routing.solve_vrp(
                    (depot.partner_latitude, depot.partner_longitude), stops, vehicle_data,
                    road_factor=self.route_road_factor or 1.3, speed_kmh=self.route_speed_kmh or 40.0,
                    allow_drop=True, drop_penalty=routing.BIG, balance=False,
                    time_limit=min(self._or_effective_time_limit(), 10), use_time=bool(self.route_eta_field_id),
                    matrices=matrices)
                if probe['dropped']:
                    log.append(self.env._("These stops cannot fit: %s",
                                          ', '.join(by_id[r].display_name for r in probe['dropped'][:20])))
        kpis = []
        if lines:
            kpis = self._or_route_kpis(records, stops, vehicles, depot, result, matrices)
        result.update({'lines': lines, 'constraint_lines': [], 'log': log,
                       'departure': departure, 'kpis': kpis,
                       'inputs': {
                           'departure': departure, 'depot': [depot.partner_latitude, depot.partner_longitude],
                           'speed_kmh': self.route_speed_kmh, 'road_factor': self.route_road_factor,
                           'skip_allowed': self.route_allow_drop, 'skip_penalty_km': self.route_drop_penalty_km,
                           'vehicles': [dict(data, name=v.name) for data, v in zip(vehicle_data, vehicles)],
                           'stops': [dict(stop, name=names[stop['key']]) for stop in stops],
                           'closed_window_stops': closed,
                           'road_distances': bool(matrices),
                       }})
        return result

    OSRM_MAX_POINTS = 100  # default table size of an OSRM server

    def _or_route_road_matrices(self, points, log):
        """Road distances (m) and driving times (s) from the OSRM server set in Settings, or None.

        Only used when an administrator set a server; any problem falls back to straight lines.
        """
        url = (self.env['ir.config_parameter'].sudo().get_param('operations_research.osrm_url') or '').strip()
        if not url:
            return None
        if len(points) > self.OSRM_MAX_POINTS:
            log.append(self.env._("More than %s places: straight-line distances were used instead of road "
                                  "distances.", self.OSRM_MAX_POINTS - 1))
            return None
        try:
            import requests  # noqa: PLC0415 - only needed when a road server is set
            coords = ';'.join('%.6f,%.6f' % (lng, lat) for lat, lng in points)
            response = requests.get('%s/table/v1/driving/%s' % (url.rstrip('/'), coords),
                                    params={'annotations': 'distance,duration'}, timeout=20)
            response.raise_for_status()
            data = response.json()
            if data.get('code') != 'Ok':
                raise ValueError(data.get('message') or data.get('code'))
            far = routing.BIG // max(len(points), 1)
            dist = [[int(round(v)) if v is not None else far for v in row] for row in data['distances']]
            dur = [[int(round(v)) if v is not None else far for v in row] for row in data['durations']]
        except Exception as e:  # noqa: BLE001 - never fail a plan because of the road server
            log.append(self.env._("The road distances server could not be used (%s): straight-line distances "
                                  "were used instead.", e))
            return None
        log.append(self.env._("Road distances and driving times come from the road distances server."))
        return dist, dur

    def _or_route_kpis(self, records, stops, vehicles, depot, result, matrices=None):
        """Kilometres of the routes the records have now (vehicle + stop order) vs the proposal."""
        _ = self.env._
        served_after = sum(len(route) for route in result['routes'].values())
        kpis = []
        before_km, served_before, comparable = 0.0, 0, False
        if self.route_vehicle_field_id:
            by_target = {v.target_ref.id: v for v in vehicles if v.target_ref}
            location = {stop['key']: (stop['lat'], stop['lng']) for stop in stops}
            current = {}
            for rec in records:
                value = rec[self.route_vehicle_field_id.name]
                vehicle = by_target.get(value.id) if value else None
                if vehicle and rec.id in location:
                    order = (rec[self.route_sequence_field_id.name] if self.route_sequence_field_id else 0,
                             rec[self.route_eta_field_id.name] or fields.Datetime.now()
                             if self.route_eta_field_id else 0, rec.id)
                    current.setdefault(vehicle.id, []).append((order, rec.id))
            factor = self.route_road_factor or 1.3
            home = (depot.partner_latitude, depot.partner_longitude)
            index = {stop['key']: i for i, stop in enumerate(stops, 1)}  # 0 = depot, as in the solver
            for stops_of_vehicle in current.values():
                keys = [key for _order, key in sorted(stops_of_vehicle)]
                if matrices:
                    path = [0] + [index[key] for key in keys] + [0]
                    before_km += sum(matrices[0][a][b] for a, b in zip(path, path[1:])) / 1000.0
                else:
                    path = [home] + [location[key] for key in keys] + [home]
                    before_km += sum(routing.haversine_km(*a, *b) * factor for a, b in zip(path, path[1:]))
                served_before += len(stops_of_vehicle)
            comparable = served_before > 0 and served_before >= served_after
            kpis.append(self._or_kpi(_("Stops served"), served_before, served_after, better='higher'))
        kpis.insert(0, self._or_kpi(_("Kilometres"), round(before_km, 1), round(result['objective'], 1),
                                    unit=_("km"), has_baseline=comparable))
        return kpis

    def _or_route_line(self, rec, snapshot, vehicle, sequence, eta, leg_km):
        before_vehicle = rec[self.route_vehicle_field_id.name] if self.route_vehicle_field_id else None
        return {
            'sequence': sequence,
            'res_model': self.model_name,
            'res_id': rec.id,
            'res_name': self._or_record_label(rec),
            'route_vehicle_id': vehicle.id if vehicle else False,
            'assigned_name': vehicle.name if vehicle else False,
            'assigned_res_id': vehicle.target_ref.id if vehicle and vehicle.target_ref else 0,
            'assigned_before_name': before_vehicle.display_name if before_vehicle else False,
            'value_before': (float(rec[self.route_sequence_field_id.name] or 0)
                             if self.route_sequence_field_id else 0.0),
            'value': float(sequence),
            'route_eta': eta,
            'route_leg_km': leg_km,
            'route_dropped': vehicle is None,
            'route_stop_name': (rec[self.route_partner_field_id.name].display_name
                                if self.route_location_mode == 'partner' and self.route_partner_field_id
                                else rec.display_name),
            'snapshot': snapshot[rec.id],
        }

    def _or_written_fields_routing(self):
        return [self.route_vehicle_field_id.name, self.route_sequence_field_id.name,
                self.route_eta_field_id.name]

    def _or_snapshot_routing(self, records):
        names = [f.name for f in (self.route_vehicle_field_id, self.route_sequence_field_id,
                                  self.route_eta_field_id) if f]
        result = {}
        for rec in records:
            parts = []
            for name in names:
                value = rec[name]
                parts.append(str(value.id if isinstance(value, models.BaseModel) else value or ''))
            result[rec.id] = '|'.join(parts)
        return result

    def _or_apply_routing(self, run, lines):
        Model = self._or_get_model()
        values = {}
        for line in lines:
            if line.route_dropped:
                # A skipped stop keeps its date and stop number (erasing a date can also be refused,
                # e.g. the scheduled date of a transfer): only the vehicle is taken off.
                vals = {}
                if self.route_vehicle_field_id and not Model._fields[self.route_vehicle_field_id.name].required:
                    vals[self.route_vehicle_field_id.name] = False
            else:
                vals = {}
                if self.route_vehicle_field_id:
                    vals[self.route_vehicle_field_id.name] = line.route_vehicle_id.target_ref.id
                if self.route_sequence_field_id:
                    vals[self.route_sequence_field_id.name] = int(line.value)
                if self.route_eta_field_id:
                    vals[self.route_eta_field_id.name] = line.route_eta
            values[line.res_id] = vals
        self._or_write_grouped(Model, values)
