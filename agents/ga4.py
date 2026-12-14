"""
Agente Google Analytics 4 (GA4).

Descarga sesiones y métricas genéricas de tráfico por MES para cada cliente que
tenga `clients.ga4_property_id`, y las guarda en `ga4_metrics_monthly`:
  - sessions, total_users, new_users, engaged_sessions, screen_page_views,
    avg_session_duration, conversions
  - organic_sessions / paid_sessions (desglose por canal por defecto)

Usa la Analytics Data API (google-analytics-data) con la MISMA cuenta de servicio
que Search Console (secret GSC_SERVICE_ACCOUNT_JSON), pero con el scope de Analytics.
La cuenta de servicio debe estar añadida como Lector en cada propiedad GA4.

Uso:
  python agents/ga4.py [client_id] [--months N]
"""
import os
import sys
import json
from datetime import date
from dateutil.relativedelta import relativedelta
from dotenv import load_dotenv

from google.oauth2 import service_account
from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import (
    DateRange, Dimension, Metric, RunReportRequest, FilterExpression, Filter,
)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from db_client import DBClient

load_dotenv()
db = DBClient()

SCOPES = ['https://www.googleapis.com/auth/analytics.readonly']
MONTHS = int(os.getenv('GA4_MONTHS', '13'))   # meses hacia atrás (13 → año actual + mismo mes año anterior)

# Métricas genéricas de tráfico. 'conversions' puede no existir en propiedades nuevas
# (migradas a keyEvents); se pide aparte con fallback para no romper el resto.
CORE_METRICS = ['sessions', 'totalUsers', 'newUsers', 'engagedSessions',
                'screenPageViews', 'averageSessionDuration']


def get_ga4_client():
    json_content = os.getenv('GSC_SERVICE_ACCOUNT_JSON')
    if json_content:
        info = json.loads(json_content)
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    else:
        path = os.getenv('GSC_CREDENTIALS_PATH')
        creds = service_account.Credentials.from_service_account_file(path, scopes=SCOPES)
    return BetaAnalyticsDataClient(credentials=creds)


def save_run(client_id, status, input_summary=None, output_summary=None, error=None):
    db.execute("""
        INSERT INTO agent_runs (client_id, agent_name, status, finished_at, input_summary, output_summary, error_message)
        VALUES (?, 'ga4', ?, NOW(), ?, ?, ?)
    """, [client_id, status,
          json.dumps(input_summary) if input_summary else None,
          json.dumps(output_summary) if output_summary else None, error])


def ym(raw):
    """'202609' → '2026-09'."""
    return raw[:4] + '-' + raw[4:6] if raw and len(raw) >= 6 else raw


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def is_paid(channel):
    ch = (channel or '').lower()
    return ch.startswith('paid') or ch in ('display', 'cross-network')


def is_organic(channel):
    # SEO/GEO: búsqueda orgánica + asistentes de IA (ChatGPT, Perplexity… = canal "AI Assistant" de GA4,
    # fruto del trabajo de posicionamiento). NO incluye Organic Social/Video ni Direct.
    ch = (channel or '').lower()
    return ch == 'organic search' or 'ai assistant' in ch or ch == 'organic ai'


def run_for_client(client, months=MONTHS):
    prop = str(client.get('ga4_property_id') or '').strip().replace('properties/', '')
    if not prop:
        return
    ga = get_ga4_client()
    property_id = f"properties/{prop}"
    start = (date.today().replace(day=1) - relativedelta(months=months - 1)).isoformat()
    end = date.today().isoformat()
    date_range = [DateRange(start_date=start, end_date=end)]

    # ── Consulta 1: métricas generales por mes ──
    metrics = list(CORE_METRICS)
    conv_ok = True
    try:
        req = RunReportRequest(
            property=property_id, date_ranges=date_range,
            dimensions=[Dimension(name='yearMonth')],
            metrics=[Metric(name=m) for m in metrics + ['conversions']],
        )
        resp = ga.run_report(req)
        metrics = metrics + ['conversions']
    except Exception:
        conv_ok = False
        req = RunReportRequest(
            property=property_id, date_ranges=date_range,
            dimensions=[Dimension(name='yearMonth')],
            metrics=[Metric(name=m) for m in metrics],
        )
        resp = ga.run_report(req)

    monthly = {}
    for row in resp.rows:
        m = ym(row.dimension_values[0].value)
        vals = {metrics[i]: _num(row.metric_values[i].value) for i in range(len(metrics))}
        monthly[m] = {
            'sessions': int(vals.get('sessions', 0)),
            'total_users': int(vals.get('totalUsers', 0)),
            'new_users': int(vals.get('newUsers', 0)),
            'engaged_sessions': int(vals.get('engagedSessions', 0)),
            'screen_page_views': int(vals.get('screenPageViews', 0)),
            'avg_session_duration': round(vals.get('averageSessionDuration', 0), 2),
            'conversions': round(vals.get('conversions', 0), 2) if conv_ok else 0,
            'organic_sessions': 0, 'paid_sessions': 0,
            'organic_conversions': 0.0, 'paid_conversions': 0.0,
        }

    # ── Consulta 2: sesiones Y conversiones por canal (organic/paid) ──
    ch_metrics = ['sessions', 'conversions']
    try:
        req2 = RunReportRequest(
            property=property_id, date_ranges=date_range,
            dimensions=[Dimension(name='yearMonth'), Dimension(name='sessionDefaultChannelGroup')],
            metrics=[Metric(name=x) for x in ch_metrics],
        )
        resp2 = ga.run_report(req2)
    except Exception:
        ch_metrics = ['sessions']   # propiedades nuevas sin 'conversions' por canal
        try:
            req2 = RunReportRequest(
                property=property_id, date_ranges=date_range,
                dimensions=[Dimension(name='yearMonth'), Dimension(name='sessionDefaultChannelGroup')],
                metrics=[Metric(name='sessions')],
            )
            resp2 = ga.run_report(req2)
        except Exception as e:
            resp2 = None
            print(f"    (sin desglose por canal: {e})")
    if resp2 is not None:
        for row in resp2.rows:
            m = ym(row.dimension_values[0].value)
            channel = row.dimension_values[1].value
            if m not in monthly:
                continue
            s = int(_num(row.metric_values[0].value))
            cv = round(_num(row.metric_values[1].value), 2) if len(ch_metrics) > 1 else 0.0
            if is_organic(channel):
                monthly[m]['organic_sessions'] += s
                monthly[m]['organic_conversions'] += cv
            elif is_paid(channel):
                monthly[m]['paid_sessions'] += s
                monthly[m]['paid_conversions'] += cv

    if not monthly:
        save_run(client['id'], 'success', {'property': prop}, {'months': 0}, None)
        print(f"  · {client['name']}: sin filas GA4")
        return

    rows = []
    for m, d in monthly.items():
        rows.append([client['id'], m, d['sessions'], d['total_users'], d['new_users'],
                     d['engaged_sessions'], d['screen_page_views'], d['avg_session_duration'],
                     d['conversions'], d['organic_sessions'], d['paid_sessions'],
                     d['organic_conversions'], d['paid_conversions']])
    db.execute_many("""
        INSERT INTO ga4_metrics_monthly
            (client_id, month, sessions, total_users, new_users, engaged_sessions,
             screen_page_views, avg_session_duration, conversions, organic_sessions, paid_sessions,
             organic_conversions, paid_conversions)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON DUPLICATE KEY UPDATE
            sessions=VALUES(sessions), total_users=VALUES(total_users), new_users=VALUES(new_users),
            engaged_sessions=VALUES(engaged_sessions), screen_page_views=VALUES(screen_page_views),
            avg_session_duration=VALUES(avg_session_duration), conversions=VALUES(conversions),
            organic_sessions=VALUES(organic_sessions), paid_sessions=VALUES(paid_sessions),
            organic_conversions=VALUES(organic_conversions), paid_conversions=VALUES(paid_conversions)
    """, rows)

    # ── Consulta 3: sesiones y usuarios por PAÍS y mes → ga4_country_monthly ──
    try:
        req3 = RunReportRequest(
            property=property_id, date_ranges=date_range,
            dimensions=[Dimension(name='yearMonth'), Dimension(name='country'), Dimension(name='countryId')],
            metrics=[Metric(name='sessions'), Metric(name='totalUsers')],
        )
        resp3 = ga.run_report(req3)
        crows = []
        for row in resp3.rows:
            m = ym(row.dimension_values[0].value)
            country = (row.dimension_values[1].value or '(sin definir)')[:100]
            cid = (row.dimension_values[2].value or '')[:4]
            s = int(_num(row.metric_values[0].value))
            u = int(_num(row.metric_values[1].value))
            if m in monthly and (s or u):
                crows.append([client['id'], m, country, cid, s, u])
        # Refresco completo (el agente reescanea todo el rango cada día).
        db.execute("DELETE FROM ga4_country_monthly WHERE client_id = ?", [client['id']])
        if crows:
            db.execute_many("""
                INSERT INTO ga4_country_monthly (client_id, month, country, country_id, sessions, total_users)
                VALUES (?, ?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE sessions=VALUES(sessions), total_users=VALUES(total_users), country_id=VALUES(country_id)
            """, crows)
    except Exception as e:
        print(f"    (sin desglose por país: {e})")

    # ── Consulta 4: conversiones por EVENTO y canal (organic/paid) → ga4_conv_event_monthly ──
    try:
        req4 = RunReportRequest(
            property=property_id, date_ranges=date_range,
            dimensions=[Dimension(name='yearMonth'), Dimension(name='sessionDefaultChannelGroup'), Dimension(name='eventName')],
            metrics=[Metric(name='conversions')],
        )
        resp4 = ga.run_report(req4)
        agg = {}
        for row in resp4.rows:
            m = ym(row.dimension_values[0].value)
            ch = row.dimension_values[1].value
            ev = (row.dimension_values[2].value or '')[:120]
            cv = round(_num(row.metric_values[0].value), 2)
            if m not in monthly or cv <= 0 or not ev:
                continue
            chan = 'organic' if is_organic(ch) else ('paid' if is_paid(ch) else 'other')
            agg[(m, chan, ev)] = agg.get((m, chan, ev), 0.0) + cv
        db.execute("DELETE FROM ga4_conv_event_monthly WHERE client_id = ?", [client['id']])
        if agg:
            crows = [[client['id'], k[0], k[1], k[2], round(v, 2)] for k, v in agg.items()]
            db.execute_many("""INSERT INTO ga4_conv_event_monthly (client_id, month, channel, event_name, conversions)
                VALUES (?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE conversions=VALUES(conversions)""", crows)
    except Exception as e:
        print(f"    (sin conversiones por evento: {e})")

    # ── Consulta 5: conversiones por DÍA y canal (últimos 95 días) → ga4_conv_daily ──
    try:
        start95 = (date.today() - relativedelta(days=95)).isoformat()
        req5 = RunReportRequest(
            property=property_id, date_ranges=[DateRange(start_date=start95, end_date=end)],
            dimensions=[Dimension(name='date'), Dimension(name='sessionDefaultChannelGroup')],
            metrics=[Metric(name='conversions')],
        )
        resp5 = ga.run_report(req5)
        daily = {}
        for row in resp5.rows:
            draw = row.dimension_values[0].value  # YYYYMMDD
            if len(draw) < 8:
                continue
            d_iso = draw[:4] + '-' + draw[4:6] + '-' + draw[6:8]
            ch = row.dimension_values[1].value
            cv = round(_num(row.metric_values[0].value), 2)
            if cv <= 0:
                continue
            slot = daily.setdefault(d_iso, [0.0, 0.0, 0.0])
            slot[2] += cv
            if is_organic(ch):
                slot[0] += cv
            elif is_paid(ch):
                slot[1] += cv
        db.execute("DELETE FROM ga4_conv_daily WHERE client_id = ?", [client['id']])
        if daily:
            drows = [[client['id'], d, round(v[0], 2), round(v[1], 2), round(v[2], 2)] for d, v in daily.items()]
            db.execute_many("""INSERT INTO ga4_conv_daily (client_id, date, organic_conv, paid_conv, total_conv)
                VALUES (?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE organic_conv=VALUES(organic_conv), paid_conv=VALUES(paid_conv), total_conv=VALUES(total_conv)""", drows)
    except Exception as e:
        print(f"    (sin conversiones por día: {e})")

    # ── Consulta 6: COMPRAS con detalle (nº pedido/reserva, importe, qué se compró) → ga4_purchases ──
    # Solo clientes con ecommerce (evento purchase con transaction_id). Refresco completo por cliente.
    try:
        req6 = RunReportRequest(
            property=property_id, date_ranges=date_range,
            dimensions=[Dimension(name='date'), Dimension(name='transactionId'), Dimension(name='sessionDefaultChannelGroup')],
            metrics=[Metric(name='ecommercePurchases'), Metric(name='purchaseRevenue'), Metric(name='itemsPurchased')],
            limit=10000,
        )
        resp6 = ga.run_report(req6)
        purchases = {}
        for row in resp6.rows:
            draw = row.dimension_values[0].value
            tid = (row.dimension_values[1].value or '').strip()[:120]
            if len(draw) < 8 or not tid or tid == '(not set)':
                continue
            ch = row.dimension_values[2].value
            p = purchases.setdefault(tid, {'date': draw[:4] + '-' + draw[4:6] + '-' + draw[6:8],
                                           'channel_raw': ch, 'revenue': 0.0, 'qty': 0.0, 'items': []})
            p['revenue'] += _num(row.metric_values[1].value)
            p['qty'] += _num(row.metric_values[2].value)
        if purchases:
            # Productos de cada compra (nombre, unidades, importe de la línea)
            req7 = RunReportRequest(
                property=property_id, date_ranges=date_range,
                dimensions=[Dimension(name='transactionId'), Dimension(name='itemName')],
                metrics=[Metric(name='itemsPurchased'), Metric(name='itemRevenue')],
                limit=10000,
            )
            for row in ga.run_report(req7).rows:
                tid = (row.dimension_values[0].value or '').strip()[:120]
                if tid in purchases:
                    purchases[tid]['items'].append({'name': (row.dimension_values[1].value or '')[:120],
                                                    'qty': round(_num(row.metric_values[0].value), 2),
                                                    'revenue': round(_num(row.metric_values[1].value), 2)})
        db.execute("DELETE FROM ga4_purchases WHERE client_id = ?", [client['id']])
        if purchases:
            prow = []
            for tid, p in purchases.items():
                chan = 'organic' if is_organic(p['channel_raw']) else ('paid' if is_paid(p['channel_raw']) else 'other')
                items = sorted(p['items'], key=lambda x: -x['revenue'])
                prow.append([client['id'], p['date'], tid, chan, p['channel_raw'][:80], round(p['revenue'], 2),
                             round(p['qty'], 2), json.dumps(items, ensure_ascii=False)])
            db.execute_many("""INSERT INTO ga4_purchases (client_id, date, transaction_id, channel, channel_raw, revenue, items_qty, items_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE date=VALUES(date), channel=VALUES(channel), channel_raw=VALUES(channel_raw),
                  revenue=VALUES(revenue), items_qty=VALUES(items_qty), items_json=VALUES(items_json)""", prow)
            print(f"    compras: {len(prow)} con detalle")
    except Exception as e:
        print(f"    (sin detalle de compras: {e})")

    # ── Consulta 7: embudo traído por GOOGLE ADS (sesiones google / cpc) por mes → ga4_ads_events_monthly ──
    # Lo que aportan los anuncios aunque no cierren compra: fichas vistas, motor de reservas, carritos, leads…
    try:
        req8 = RunReportRequest(
            property=property_id, date_ranges=date_range,
            dimensions=[Dimension(name='yearMonth'), Dimension(name='eventName')],
            metrics=[Metric(name='eventCount'), Metric(name='totalUsers')],
            dimension_filter=FilterExpression(filter=Filter(
                field_name='sessionSourceMedium', string_filter=Filter.StringFilter(value='google / cpc'))),
            limit=10000,
        )
        skip = {'page_view', 'user_engagement', 'session_start', 'first_visit', 'scroll'}
        erows = []
        for row in ga.run_report(req8).rows:
            m = ym(row.dimension_values[0].value)
            ev = (row.dimension_values[1].value or '')[:120]
            if m not in monthly or not ev or ev in skip:
                continue
            erows.append([client['id'], m, ev, int(_num(row.metric_values[0].value)), int(_num(row.metric_values[1].value))])
        db.execute("DELETE FROM ga4_ads_events_monthly WHERE client_id = ?", [client['id']])
        if erows:
            db.execute_many("""INSERT INTO ga4_ads_events_monthly (client_id, month, event_name, events, users)
                VALUES (?, ?, ?, ?, ?) ON DUPLICATE KEY UPDATE events=VALUES(events), users=VALUES(users)""", erows)
    except Exception as e:
        print(f"    (sin embudo de Ads: {e})")

    last = sorted(monthly.keys())[-1]
    print(f"  ✓ {client['name']}: {len(rows)} meses · último {last} = {monthly[last]['sessions']} sesiones")
    save_run(client['id'], 'success', {'property': prop, 'months': months},
             {'rows': len(rows), 'last_month': last, 'last_sessions': monthly[last]['sessions']}, None)


def main():
    args = [a for a in sys.argv[1:]]
    months = MONTHS
    if '--months' in args:
        i = args.index('--months'); months = int(args[i + 1]); del args[i:i + 2]
    client_id = args[0] if args else None

    if client_id:
        clients = db.query("SELECT id, name, ga4_property_id FROM clients WHERE id = ?", [client_id])
    else:
        clients = db.query("SELECT id, name, ga4_property_id FROM clients WHERE active = 1 AND ga4_property_id IS NOT NULL AND ga4_property_id <> ''")

    print(f"GA4 · {len(clients)} cliente(s) con propiedad · {months} meses")
    for c in clients:
        try:
            run_for_client(c, months)
        except Exception as e:
            print(f"  ⚠ {c['name']}: {e}")
            save_run(c['id'], 'error', None, None, str(e)[:300])


if __name__ == '__main__':
    main()
