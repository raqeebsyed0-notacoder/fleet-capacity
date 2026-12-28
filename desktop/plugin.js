/**
 * Fleet Capacity - Hermes desktop page (read only)
 *
 * Plain ESM, uncompiled. Only @hermes/plugin-sdk, react and
 * react/jsx-runtime are imported. Data comes from the fleet-capacity
 * dashboard API via ctx.rest('/summary') with no query string.
 * No JSX syntax: jsx and jsxs only.
 */

import { Badge, EmptyState, ROUTES_AREA, SIDEBAR_NAV_AREA, useQuery } from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'fleet-capacity'
const PATH = '/fleet-capacity'

function text(value) {
  return value === null || value === undefined || value === '' ? '-' : String(value)
}

function pctText(value) {
  if (value === null || value === undefined || value === '') return '-'
  const n = Number(value)
  if (Number.isNaN(n)) return String(value)
  return n.toFixed(2) + '% used'
}

function moneyText(value) {
  if (value === null || value === undefined || value === '') return '-'
  const n = Number(value)
  if (Number.isNaN(n)) return String(value)
  return '$' + n.toFixed(2) + ' remaining'
}

const cardStyle = {
  border: '1px solid',
  borderRadius: '6px',
  padding: '10px 12px',
  minWidth: '220px',
  flex: '1 1 220px'
}

const rowStyle = {
  display: 'flex',
  flexWrap: 'wrap',
  gap: '8px'
}

function ProviderCard(props) {
  const title = props.title
  const p = props.provider || {}
  const rows = []
  if (props.kind === 'nvidia') {
    rows.push(jsx('div', { children: text(p.note || 'No public quota API. Per model request rate limits are unpublished and visible only in the NVIDIA UI.') }, 'note'))
  } else {
    rows.push(jsx('div', { children: pctText(p.percent_used !== undefined ? p.percent_used : p.utilisation_pct) }, 'pct'))
    rows.push(jsx('div', { children: moneyText(p.remaining_usd) }, 'remaining'))
    rows.push(jsx('div', { children: 'Gate noncritical: ' + text(p.gate_noncritical) }, 'gate'))
  }
  rows.push(jsx('div', { children: 'Status: ' + text(p.status) }, 'status'))
  return jsxs('div', {
    style: cardStyle,
    children: [
      jsxs('div', {
        style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '8px' },
        children: [
          jsx('strong', { children: title }),
          jsx(Badge, { children: text(p.status) })
        ]
      }),
      jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: '4px', marginTop: '8px' }, children: rows })
    ]
  })
}

function FleetCapacityPage(props) {
  const ctx = props.ctx
  const summaryQuery = useQuery({
    queryKey: [ID, 'summary'],
    queryFn: function () { return ctx.rest('/summary') }
  })

  const data = summaryQuery.data || {}
  const providers = data.providers || {}
  const thresholds = data.thresholds || {}
  const routeMatrix = data.route_matrix || {}
  const lanes = Array.isArray(routeMatrix.lanes) ? routeMatrix.lanes : []

  const laneRows = lanes.map(function (lane) {
    const key = lane.lane || lane.seat || 'lane'
    return jsxs('div', {
      style: { border: '1px solid', borderRadius: '6px', padding: '8px 10px' },
      children: [
        jsx('div', { children: text(lane.lane) }),
        jsx('div', { children: 'Seat: ' + text(lane.seat) }),
        jsx('div', { children: 'Primary: ' + text(lane.primary) + '  Fallback: ' + text(lane.fallback) })
      ]
    }, key)
  })

  return jsxs('div', {
    style: { height: '100%', overflow: 'auto', padding: '16px', display: 'flex', flexDirection: 'column', gap: '12px' },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' },
        children: [
          jsx('h1', { style: { fontSize: '16px', margin: '0' }, children: 'Fleet Capacity' }),
          jsx(Badge, { children: 'read only snapshot' }),
          jsx('span', { children: 'Last refresh: ' + text(data.last_refresh || data.generated_at_utc) })
        ]
      }),

      summaryQuery.error
        ? jsx('div', {
            style: { border: '1px solid', borderRadius: '6px', padding: '8px 10px' },
            children: String(summaryQuery.error.message || summaryQuery.error)
          })
        : null,

      summaryQuery.isFetching
        ? jsx('div', { children: 'Loading capacity...' })
        : null,

      jsxs('div', {
        style: rowStyle,
        children: [
          jsx(ProviderCard, { title: 'OpenRouter', provider: providers.openrouter, kind: 'openrouter' }, 'openrouter'),
          jsx(ProviderCard, { title: 'Nous Portal', provider: providers.nous_portal, kind: 'nous' }, 'nous'),
          jsx(ProviderCard, { title: 'NVIDIA NIM', provider: providers.nvidia_nim, kind: 'nvidia' }, 'nvidia')
        ]
      }),

      jsxs('div', {
        style: { border: '1px solid', borderRadius: '6px', padding: '10px 12px', display: 'flex', flexDirection: 'column', gap: '4px' },
        children: [
          jsx('strong', { children: 'Thresholds' }),
          jsx('div', { children: 'Noncritical reserve line: ' + text(thresholds.noncritical_reserve_line_pct_used) + '% used (delegate_task blocked at or above this for OpenRouter)' }),
          jsx('div', { children: 'Critical floor: ' + text(thresholds.critical_floor_pct_used) + '% used' }),
          jsx('div', { children: 'Snapshot stale: ' + text(data.snapshot_stale) + '  Mode: ' + text(data.mode) })
        ]
      }),

      jsxs('div', {
        style: { display: 'flex', flexDirection: 'column', gap: '6px' },
        children: [
          jsx('strong', { children: 'Route matrix lanes' }),
          lanes.length
            ? jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: '6px' }, children: laneRows })
            : jsx(EmptyState, { title: 'No route lanes', description: 'Route matrix is not available in the current snapshot.' })
        ]
      })
    ]
  })
}

export default {
  id: ID,
  name: 'Fleet Capacity',
  defaultEnabled: true,
  register(ctx) {
    ctx.register({
      id: 'page',
      area: ROUTES_AREA,
      data: { path: PATH },
      render: function () { return jsx(FleetCapacityPage, { ctx: ctx }) }
    })

    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      data: { path: PATH, label: 'Fleet Capacity', codicon: 'pulse' }
    })
  }
}
