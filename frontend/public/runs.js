import { deviceLabel, historyRow, modelWarning, results, state, write } from './results.js'

const $ = selector => document.querySelector(selector)
const path = id => 'projects/' + id + '/runs'
const terminal = run => ['completed', 'failed', 'stopped'].includes(run.final?.status ?? run.status)
const targetOf = run => run.final ? 'final' : 'training'
const unavailable = 'Training runs aren’t available on this server yet.'

export function initRuns(api) {
  const projects = new Map()
  let current, active, selected, displayed, next, ready, loading
  let timer, read, page, blocked = false
  let reservation = ''
  const rows = new Map()

  function controls() {
    if (!current) return
    const { pending, stopping, sending, message } = current
    const locked = blocked || !!reservation || loading || sending || !!pending || !!stopping
    $('#train').disabled = locked || !ready || !!active
    write('#activeRun', active ? state(active) + ' · ' + active.head.slice(0, 8) + ' · ' + deviceLabel(active) : '')
    $('#stopRun').hidden = !active?.actions.includes('stop')
    $('#viewActive').hidden = !active || blocked
    $('#stopRun').disabled = blocked || sending ||
      (stopping && stopping.id === active?.run_id && stopping.target === targetOf(active))
    $('#scoreFinal').hidden = !displayed?.actions.includes('final')
    $('#scoreFinal').disabled = locked || !!active || displayed?.version < current.versions.get(selected)
    $('#retryRun').hidden = blocked || sending || !(stopping || pending)
    const retry = stopping ? 'Stop' : pending?.body.version ? 'Final' : 'Train'
    const notice = stopping || pending ? 'Delivery uncertain. Retry sends the original ' + retry + ' request.' : message
    write('#runNotice', blocked ? '' : sending ? 'Sending…' : notice)
    $('#older').hidden = !next
    $('#older').disabled = blocked || !!page
    for (const [id, button] of rows) {
      button.setAttribute('aria-current', id === selected)
      button.disabled = blocked
    }
  }

  function select(id) {
    if (selected === id) return
    selected = id
    displayed = null
    $('#snapshot').hidden = true
    for (const details of document.querySelectorAll('#snapshot details')) details.open = false
  }

  function view(id) {
    select(id)
    write('#runRead', 'Loading run…')
    refresh(loading)
    $('#results h2').focus()
    $('#results').scrollIntoView({ block: 'start' })
  }

  $('#viewActive').onclick = () => view(active.run_id)

  function remember(run) {
    if (run.project_id !== current.id || run.version < current.versions.get(run.run_id)) return false
    current.versions.set(run.run_id, run.version)
    if (!current.sending) {
      const { pending, stopping } = current
      if (stopping?.id === run.run_id &&
          (stopping.target !== targetOf(run) || !run.actions.includes('stop'))) {
        current.stopping = null
      }
      if (pending?.id === run.run_id) {
        const { action_id, version } = pending.body
        const accepted = !version || run.final?.action_id === action_id
        if (accepted || run.version > version) {
          current.pending = null
          current.message = accepted ? '' : 'Run changed. Review the latest results before deciding again.'
          if (!version && selected === pending.selection) select(run.run_id)
        }
      }
    }
    const row = rows.get(run.run_id)
    if (row) historyRow(row, run)
    return true
  }

  function history(list, older = false) {
    // A disjoint first page may have skipped runs before the old cursor.
    if (!older && rows.size && list.next && !list.runs.some(run => rows.has(run.run_id))) {
      page?.abort()
      page = null
      rows.clear()
      $('#runList').replaceChildren()
    }
    // Insert new runs ahead of the pages already open. Keep focused rows in place.
    let previous
    for (const run of list.runs) {
      const id = run.run_id
      if (!rows.has(id)) {
        const button = document.createElement('button')
        button.onclick = () => view(id)
        rows.set(id, button)
        if (previous) previous.after(button)
        else if (older) $('#runList').append(button)
        else $('#runList').prepend(button)
      }
      previous = rows.get(id)
      if (!remember(run) && !previous.firstChild) previous.textContent = 'Refreshing run…'
    }
    if (older || rows.size <= list.runs.length) next = list.next
    write('#historyStatus', rows.size ? '' : 'No runs yet.')
  }

  function visible() {
    return current && !blocked && !document.hidden && !$('#barrack').hidden
  }

  function stopReads() {
    clearTimeout(timer)
    read?.abort()
    read = null
  }

  // A new selection, receipt or visibility change supersedes the entire read cycle.
  async function refresh(listing = true, delay = 2000, follow = null) {
    stopReads()
    if (!visible()) return
    const controller = read = new AbortController()
    const get = url => api(url, AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]))
    try {
      if (listing) loading = true
      controls()
      if (listing) {
        const list = await get(path(current.id))
        if (read !== controller) return
        if (list.active && !remember(list.active)) throw new Error('Old list')
        active = list.active
        ready = list.ready
        write('#trainDevice', deviceLabel(list))
        history(list)
        write('#availability', list.reason?.message ?? '')
        // A cycle reserves its ID before training has created the run.
        if (follow && (active?.run_id === follow || rows.has(follow))) select(follow)
        if (!selected) select(active?.run_id ?? list.runs[0]?.run_id ?? null)
        controls()
      }

      let ended = false
      const ids = new Set([active?.run_id, current.receipt])
      if (listing && !current.sending) {
        if (current.pending?.body.version) ids.add(current.pending.id)
        ids.add(current.stopping?.id)
      }
      if (listing || !displayed || displayed.version < current.versions.get(selected)) ids.add(selected)
      await Promise.all([...ids].filter(Boolean).map(async id => {
        const run = await get('runs/' + id)
        if (read !== controller) return
        if (run.run_id !== id || !remember(run)) throw new Error('Old snapshot')
        if (id === current.receipt) current.receipt = null
        if (!terminal(run)) active = run
        else if (active?.run_id === id) {
          active = null
          ended = true
        }
        if (id === selected && displayed?.version !== run.version) {
          displayed = run
          results(run)
          $('#snapshot').hidden = false
        }
        controls()
      }))
      if (read !== controller) return
      loading = false
      write('#runRead', '')
      controls()
      if (ended) return refresh()
      if (active) timer = setTimeout(() => refresh(false), 2000)
    } catch (error) {
      if (read !== controller) return
      stopReads()
      write('#runRead', error.code === 'not_found' ? unavailable :
        error.code ? error.message : 'Waiting for updated training results…')
      if (!error.code) {
        timer = setTimeout(() => refresh(true, Math.min(delay * 2, 30000)), delay)
      } else {
        ready = false
        loading = false
      }
      controls()
    }
  }

  $('#older').onclick = async () => {
    const controller = page = new AbortController()
    controls()
    try {
      const list = await api(path(current.id) + '?before=' + next,
        AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]))
      if (page !== controller) return
      const count = rows.size
      history(list, true)
      $('#runList').children[count]?.focus()
      if (list.active?.run_id !== active?.run_id) refresh()
    } catch (error) {
      if (page === controller) write('#historyStatus', error.code ? error.message : 'Could not load older runs. Try again.')
    } finally {
      if (page === controller) {
        page = null
        controls()
      }
    }
  }

  async function send(project, request) {
    const { id, url, body, target } = request
    project.sending = true
    const key = target ? 'stopping' : 'pending'
    project[key] = request
    controls()
    try {
      const receipt = await api(url, AbortSignal.timeout(15000), body)
      if (receipt.run_id !== id || !Number.isSafeInteger(receipt.version) || receipt.version < 1)
        throw new Error('Invalid receipt')
      project.versions.set(id, Math.max(receipt.version, project.versions.get(id) ?? 0))
      project.receipt = id
      project[key] = null
      project.message = ''
      if (current === project && !target && selected === request.selection) select(id)
    } catch (error) {
      if (error.code) {
        project[key] = null
        project.message = error.code === 'not_found' ? unavailable : error.message
        if (error.code === 'stale_run')
          project.versions.set(id, Math.max(body.version + 1, project.versions.get(id)))
      }
    } finally {
      project.sending = false
      if (current === project) {
        controls()
        refresh()
      }
    }
  }

  $('#train').onclick = () => {
    const id = crypto.randomUUID()
    send(current, { id, selection: selected, url: path(current.id), body: { run_id: id } })
  }
  $('#retryRun').onclick = () => send(current, current.stopping ?? current.pending)
  $('#stopRun').onclick = () => {
    const id = active.run_id
    const target = targetOf(active)
    send(current, { id, target, url: 'runs/' + id + '/stop', body: { action_id: crypto.randomUUID(), target } })
  }
  $('#scoreFinal').onclick = () => {
    const { run_id: id, split, prior_finals, version } = displayed
    const warning = modelWarning(displayed)
    if (!confirm('Score final month for run ' + id + '?\n' +
        split.final_start + ' up to but excluding ' + split.end +
        '\nPrior final requests for these dates: ' + prior_finals + ' (including failed or stopped jobs).' +
        '\nRepeated use to choose a model makes this month less useful as an independent check.' +
        (warning ? '\n' + warning : ''))) return
    send(current, { id, selection: id, url: 'runs/' + id + '/final', body: { action_id: crypto.randomUUID(), version } })
  }

  function resume() {
    page?.abort()
    page = null
    refresh()
  }

  document.addEventListener('visibilitychange', resume)
  window.addEventListener('pageshow', event => { if (event.persisted) resume() })
  return {
    resume, view,
    has(id) { return current.versions.has(id) },
    reserve(message) {
      reservation = message
      write('#runLock', message ? message + ' Train and Final are unavailable.' : '')
      controls()
    },
    follow(id) { refresh(true, 2000, id) },
    open(id) {
      current = projects.get(id) ?? { id, versions: new Map(), message: '' }
      projects.set(id, current)
      active = next = ready = null
      select(null)
      rows.clear()
      $('#runList').replaceChildren()
      write('#trainDevice', '')
      write('#availability', '')
      write('#historyStatus', '')
      write('#runRead', 'Loading training results…')
      resume()
    },
    close() { current = null; resume() },
    block() { blocked = true; resume(); write('#runRead', ''); controls() },
  }
}
