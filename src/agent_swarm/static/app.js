const $ = (id) => document.getElementById(id)
const paths = {
	Research: 'M3 4h6l3 2 3-2h6v15h-6l-3 2-3-2H3z M12 6v15',
	Decisions: 'M4 5h16M4 12h7M4 19h6m4-3 2 2 5-6',
	Resources: 'M3 4h18v6H3z M3 14h18v6H3z M6 7h1 M6 17h1',
	Overview: 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
	Teams:
		'M9 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8 M2 21v-2a5 5 0 0 1 5-5h4a5 5 0 0 1 5 5v2 M16 4a4 4 0 0 1 0 8 M18 14q4 1 4 6',
	Experiments: 'M9 3h6 M10 3v7L4 20q0 1 1 1h14q1 0 1-1L14 10V3 M8 14h8',
	Activity: 'M2 12h5l3-9 4 18 3-9h5',
	Board: 'M4 4h16q1 0 1 1v12q0 1-1 1H9l-6 4V5q0-1 1-1 M7 9h10 M7 13h6',
	Settings: 'M3 6h5 M12 6h9 M3 18h10 M17 18h4 M8 4h4v4H8z M13 16h4v4h-4z',
	Agent:
		'M5 6h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2 M12 6V2 M8 12v2 M16 12v2 M1 11v4 M23 11v4',
	Trophy: 'M6 3h12v5a6 6 0 0 1-12 0z M6 5H2q0 7 6 7 M18 5h4q0 7-6 7 M12 14v6 M8 21h8',
	Pause: 'M8 5v14 M16 5v14',
	Play: 'M6 4l13 8-13 8z',
	Arrow: 'M5 12h14 M14 7l5 5-5 5',
	Plus: 'M5 12h14 M12 5v14',
	Check: 'M4 12l5 5L20 6',
	Clock: 'M12 2a10 10 0 1 0 .01 0 M12 6v6l4 2',
	Atlas: 'M12 3 2 20h20z M7 20l5-9 5 9',
	Nova: 'M12 2v20 M2 12h20 M5 5l14 14 M5 19 19 5',
	Orbit: 'M12 5a7 7 0 1 0 .01 0 M3 19C-3 15 18 1 21 5S6 23 3 19Z'
}
const icon = (name, size = 18) =>
	`<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${paths[name] || paths.Agent}"/></svg>`
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => '&#' + c.charCodeAt(0) + ';')
const time = (t) => new Date(t * 1000).toTimeString().slice(0, 8)
const colors = ['#b6fa73', '#ae9bfc', '#68ccf9', '#ffc078', '#ff96c1', '#6fe4d1']
const dot = (active) => `<i class="dot ${active ? 'on' : ''}"></i>`
const empty = (label) => `<p class="pad muted">${label}</p>`
const pages = ['Overview', 'Teams', 'Experiments', 'Activity', 'Board', 'Decisions', 'Resources']
let s,
	page = 'Overview',
	detail = '',
	chart = 'Work',
	range = 60,
	online = false,
	filter = 'All',
	toastTimer
const teams = () => s.teams.filter((t) => t.state !== 'retired')
const members = (t) => s.agents.filter((a) => a.team === t)
const accent = (t) => colors[s.teams.findIndex((x) => x.name === t) % colors.length] || '#98a5b2'
const agents = () => teams().flatMap((t) => members(t.name))
const label = (k) =>
	({ Board: 'Message board', Settings: 'Run settings', Overview: 'Swarm overview' })[k] || k
const options = (arr, selected) =>
	arr.map((x) => `<option ${x === selected ? 'selected' : ''}>${esc(x)}</option>`).join('')
const close = '<button class="close" aria-label="Close">×</button>'
$('nav').innerHTML = pages
	.map(
		(p) =>
			`<button data-page="${p}" title="${p}">${icon(p)}${p === 'Board' ? label(p) : p}</button>`
	)
	.join('')
$('settings').innerHTML = icon('Settings') + 'Run settings'
$('settings').title = 'Run settings'
$('new').innerHTML = icon('Plus', 16) + 'New team'
function notify(text) {
	$('toast').hidden = false
	$('toast').textContent = text
	clearTimeout(toastTimer)
	toastTimer = setTimeout(() => ($('toast').hidden = true), 3400)
}
async function control(action) {
	const r = await fetch('/control', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json', 'X-Swarm': 'dashboard' },
		body: JSON.stringify(action)
	})
	if (!r.ok) {
		const e = await r.json()
		throw Error(typeof e.detail === 'string' ? e.detail : e.detail[0].msg)
	}
	await refresh()
}
function live() {
	const done = s && s.config.limits.turns !== 'unlimited' && s.run.turns >= s.config.limits.turns && !s.agents.some((a) => a.lease)
	const status = !online
		? 'Offline'
		: s?.run.paused
			? 'Paused'
			: s?.solved
				? 'Solved'
				: done
					? 'Complete'
					: 'Live'
	$('live').innerHTML = dot(status === 'Live' || status === 'Solved') + status
}
const metricValue = (value) => esc(typeof value === 'number' ? value : JSON.stringify(value))
function stats() {
	const all = agents(),
		busy = all.filter((a) => a.lease).length
	const problem = !s.demo && !s.problems && s.report?.tasks[0]
	const entries = [
		['Agents', all.length, busy + ' working', 'Agent'],
		['Teams', teams().length, 'of ' + s.config.limits.teams + ' allowed', 'Teams'],
		['Experiments', s.totals.trials, s.totals.promotions + ' promoted', 'Experiments'],
		s.problems
			? ['Improved', Object.values(s.problems).filter((p) => p.leader).length, 'of ' + Object.keys(s.problems).length + ' problems', 'Trophy']
			: problem
				? ['Best score', esc(problem.current), esc(problem.metric + (problem.lift ? ' · ' + problem.lift : ' · Baseline')), 'Trophy']
				: ['Best score', metricValue(s.score), typeof s.score === 'number' && typeof s.baseline === 'number' ? (s.score - s.baseline).toLocaleString('en-US', { signDisplay: 'always', maximumSignificantDigits: 5 }) + ' vs baseline' : (s.champion.ordinal ? 'Improved on baseline' : 'Baseline'), 'Trophy']
	]
	return `<div class="cards">${entries.map(([key, n, hint, glyph]) => `<div class="panel stat"><div class="metric">${key}${icon(glyph)}</div><div class="value${key === 'Best score' && typeof s.score === 'object' ? ' metrics' : ''}">${n}<small class="${key === 'Best score' ? 'green' : ''}">${hint}</small></div></div>`).join('')}</div>`
}
function timeline() {
	const now = s.completed_at || Date.now() / 1000,
		start = now - range,
		pct = (t) => 100 * Math.max(0, Math.min(1, (t - start) / range))
	const lanes = agents()
		.map((a) => {
			const events = (s.history || []).filter(
				(e) =>
					e.actor === a.id ||
					e.kind === 'recovered' ||
					(['paused', 'retired'].includes(e.kind) && (!e.target || e.target === a.team))
			)
			let bars = '',
				since = null
			function bar(from, to, active) {
				if (to < start) return
				bars += `<span class="bar ${active ? 'now' : ''}" title="${a.id} · ${time(from)} – ${active ? 'now' : time(to)}" style="left:${pct(from)}%;width:${pct(to) - pct(from)}%"></span>`
			}
			if (chart === 'Work') {
				for (const e of events) {
					if (e.kind === 'started') since = e.at
					else if (since !== null) {
						bar(since, e.at, false)
						since = null
					}
				}
				if (since !== null) bar(since, now, true)
			} else {
				const spawn = s.timeline.find((e) => e.actor === a.id)
				if (spawn) bar(spawn.at, now, false)
			}
			return `<div class="lane" style="--accent:${accent(a.team)}"><button class="plain" data-agent="${a.id}" title="${a.id}"><i class="swatch"></i>${a.role}</button><div class="bars">${bars}</div></div>`
		})
		.join('')
	return `<section class="panel"><div class="panelHead"><h2>Agent timeline</h2><div class="inline tight"><select id="chart" aria-label="Timeline type">${options(['Work', 'Lifetime'], chart)}</select><select id="range" aria-label="Time range">${[60, 300, 3600].map((x) => `<option value="${x}" ${range === x ? 'selected' : ''}>${x === 3600 ? '1 hr' : x / 60 + ' min'}</option>`).join('')}</select></div></div>
 <div class="timeline">${lanes || empty('Create a team to start.')}<div class="axis">${Array.from({ length: 6 }, (_, i) => `<span>${i === 5 ? (s.completed_at ? 'End' : 'Now') : time(start + (i * range) / 5).slice(range === 3600 ? 0 : 3, range === 3600 ? 5 : 8)}</span>`).join('')}</div>
 <div class="legend">${teams()
		.map((t) => `<span style="--accent:${accent(t.name)}"><i class="swatch"></i>${t.name}</span>`)
		.join(
			''
		)}<span class="muted">${s.timeline.filter((e) => e.kind === 'spawned' && e.at >= start).length} spawned in range</span></div></div></section>`
}
function modelLabel(model) {
	return esc(model.id + (model.profile ? ' · ' + model.harness + '/' + model.profile : ''))
}
function supervisorCard() {
	const supervisor = s.agents.find((a) => a.id === 'supervisor')
	if (!supervisor) return ''
	return `<button class="panel supervisor" data-agent="supervisor">${icon('Agent')}<b>Orchestrator</b><span class="mono">${modelLabel(s.config.models[supervisor.model])}</span>${dot(supervisor.lease)}${icon('Arrow', 15)}</button>`
}
function agent(a) {
	const model = s.config.models[a.model]
	return `<button class="agent" data-agent="${a.id}"><span class="agentName">${a.role}<small>${modelLabel(model)}</small></span>${a.failures >= 3 ? '<span class="red">Stopped</span>' : dot(a.lease)}</button>`
}
function teamCards(all = false) {
	return `<div class="teams">${
		(all ? s.teams : teams())
			.map(
				(t) => `<section class="team panel" style="--accent:${accent(t.name)}">
 <div class="panelHead"><div class="identity"><div class="emblem">${icon(['Atlas', 'Nova', 'Orbit'][s.teams.indexOf(t) % 3], 20)}</div><h2>${t.name}</h2></div>
 <button class="plain" data-team="${t.name}" aria-label="Open ${t.name}">${t.state === 'active' ? members(t.name).length : t.state} ${icon('Arrow', 15)}</button></div>
 <p class="muted">${s.assignments?.[t.name] ? '<b>' + esc(s.assignments[t.name]) + '</b> · ' : ''}${esc(t.focus)}</p>${members(t.name).map(agent).join('')}</section>`
			)
			.join('') || empty('No active teams')
	}</div>`
}
function events(list) {
	return (
		list
			.map((e) => {
				const glyph =
					{
						started: 'Play',
						finished: 'Check',
						promoted: 'Trophy',
						message: 'Board',
						spawned: 'Plus',
						created: 'Teams',
						evaluated: 'Experiments',
						paused: 'Pause'
					}[e.kind] || 'Activity'
				return `<div class="event" style="--accent:${accent(e.actor.split('/')[0])}"><div class="eventIcon">${icon(glyph, 14)}</div><div class="eventBody"><div class="row"><b>${esc(e.actor.replace('/', ' / '))}</b><time>${time(e.at)}</time></div><p>${e.kind === 'message' ? '→ ' + esc(e.target) + ' · ' : ''}${e.kind === 'promoted' ? '<span class="green">Promoted </span>' : ''}${esc(e.text)}</p></div></div>`
			})
			.join('') || empty('No events yet')
	)
}
function standings() {
	if (!s.report || (!s.problems && s.demo)) return ''
	const list = s.report.tasks
	return `<section class="panel table standings"><div class="panelHead"><h2>Verified results</h2><span class="pill">main · ${esc(s.report.revision.slice(0, 8))}</span></div>
	<table><thead><tr><th>Problem</th><th>Assigned teams</th><th>Winning team</th><th>Metric</th><th>Baseline</th><th>Best</th><th>Lift</th></tr></thead><tbody>${list.map((task) => {
		const assigned = teams().filter((t) => t.state === 'active' && (!s.problems || s.assignments[t.name] === task.key))
		return `<tr><td><details data-id="problem-${esc(task.key)}"><summary>${esc(task.title)}${s.problems?.[task.key]?.solved ? ' · Solved' : ''}</summary><p class="muted">${esc(task.description)}</p></details>${constraints(task)}</td>
		<td>${assigned.map((t) => esc(t.name)).join(', ') || '—'}</td><td>${esc(task.team || '—')}</td><td class="muted">${esc(task.metric)}</td>
		<td>${esc(task.baseline)}</td><td class="suiteScore">${esc(task.current)}</td><td class="green">${esc(task.lift || '—')}</td></tr>`
	}).join('')}</tbody></table></section>` + frontier(s.report)
}
function mergeLog() {
	if (!s.report) return ''
	const names = new Map(s.report.tasks.map((t) => [t.key, t.title]))
	const entries = [...s.report.merges].reverse()
	return `<section class="panel table mergeLog"><div class="panelHead"><h2>Merge log</h2><small>Latest 100 · main</small></div>${entries.length ?
		`<table><thead><tr><th>Commit</th><th>Problem</th><th>Team</th><th>Change</th><th>Result</th><th>Lift</th></tr></thead><tbody>${entries.map((m) =>
			`<tr><td class="mono" title="${new Date(m.at * 1000).toISOString()}">${esc(m.revision.slice(0, 8))}</td><td>${esc(names.get(m.task))}</td><td>${esc(m.team)}</td><td>${esc(m.change)}</td><td>${esc(m.before)} → ${esc(m.after)}</td><td class="green">${esc(m.lift)}</td></tr>`
		).join('')}</tbody></table>` : empty('No published improvements yet.')}</section>`
}
function overview() {
	return (
		stats() + standings() +
		`<div class="split"><div class="left">${supervisorCard()}${timeline()}<div class="section row"><h2>Teams</h2><button class="plain" data-page="Teams">View all ${icon('Arrow', 15)}</button></div>${teamCards()}</div>
 <section class="panel feed"><div class="panelHead"><h2>Live activity</h2><button class="plain" data-page="Activity">View all ${icon('Arrow', 15)}</button></div><div class="list" id="recent">${events(s.events.filter((e) => !['finished', 'step'].includes(e.kind)).slice(0, 25))}</div></section></div>`
	)
}
function decisions() {
	const records = s.decisions || []
	return `<section class="panel table decisions"><div class="panelHead"><h2>Orchestrator decisions</h2><small>Latest 100</small></div>${records.length
		? `<table><thead><tr><th>Time</th><th>Action</th><th>Target</th><th>Reason and observations</th><th>Outcome</th></tr></thead><tbody>${records.map((d) =>
			`<tr><td class="muted">${new Date(d.at * 1000).toLocaleString()}</td><td>${esc(d.action)}</td><td>${esc([d.team, d.problem].filter(Boolean).join(' · ') || 'Evaluations')}</td><td>
			<details data-id="decision-${d.id}"><summary>${esc(d.reason)}</summary><p class="muted">${esc(d.detail)}</p><pre class="mono">${esc(JSON.stringify(d.evidence, null, 2))}</pre></details>
			</td><td class="${d.outcome === 'applied' ? 'green' : 'red'}">${esc(d.outcome)}</td></tr>`).join('')}</tbody></table>`
		: empty('No management actions yet. Reviews can finish without a change.')}</section>`
}
function resources() {
	const h = s.host
	return `<div class="cards">${[
		['Execution', h.sandbox ? 'Docker' : 'Board only'],
		['Running turns', h.tasks + (s.config.limits.parallel === 'unlimited' ? '' : ' / ' + s.config.limits.parallel)],
		['Load · 1 minute', h.load],
		['Disk free', (h.disk_free_bytes / 1073741824).toFixed(1) + ' GiB'],
		['CPUs · available / host', h.effective_cpus + ' / ' + h.host_cpus],
		['Memory available', h.available_memory_bytes == null ? 'Unknown' : (h.available_memory_bytes / 1073741824).toFixed(1) + ' GiB'],
		['Evaluations · active / limit', s.evaluations.active + ' / ' + s.evaluations.limit],
		['Evaluations queued', s.evaluations.queued]
	]
		.map(
			([name, value]) =>
				`<section class="panel stat"><small>${name}</small><h2>${value}</h2></section>`
		)
		.join('')}</div>
 <section class="panel table"><div class="panelHead"><h2>Session usage</h2><small>Reported tokens</small></div>
 <table><thead><tr><th>Agent</th><th>Model and account</th><th>Turns</th><th>Input</th><th>Cache reads</th><th>Output</th><th>Unread</th><th>Workspace</th></tr></thead><tbody>
 ${s.agents.map((a) => `<tr><td><button class="plain" data-agent="${a.id}">${a.id}</button></td><td>${modelLabel(s.config.models[a.model])}</td><td>${a.turns}</td><td>${a.input_tokens.toLocaleString()}</td><td>${a.cached_tokens.toLocaleString()}</td><td>${a.output_tokens.toLocaleString()}</td><td>${a.unread}</td><td>${Math.ceil((a.workspace_bytes - 2) / 1024)} KB</td></tr>`).join('')}
 </tbody></table><p class="pad muted">Input includes cache reads and writes. Cache reads are shown separately for reference. Totals reflect usage reported by each provider.</p></section>`
}
function progression() {
	const points = [...s.progression].reverse()
	return `<section class="panel progressPanel"><div class="panelHead"><h2>Solution history · main</h2><span class="pill">${esc(s.version)}</span></div><div class="progressTrack">${points.map((t) => `<div class="milestone"><strong>${metricValue(t.score)}</strong><b>${esc(t.actor)}</b><small class="mono">${t.revision?.slice(0, 8) || 'Publishing'}</small></div>`).join(icon('Arrow', 18))}</div></section>`
}
function experiments() {
	return (
		(!s.demo && s.report ? standings() : progression()) + mergeLog() +
		`<div class="panel table"><table><thead><tr><th>Trial</th><th>Agent</th><th>Hypothesis & candidate</th><th>Score</th><th>Result</th></tr></thead><tbody>${s.trials.map((t) => `<tr><td>#${t.id}</td><td>${t.actor}</td><td><details data-id="${t.id}"><summary>${esc(t.hypothesis)}</summary><p class="mono">${esc(t.candidate)}</p></details></td><td>${metricValue(t.score)}</td><td>${t.promoted ? '<span class="green">Promoted</span><br>' + (t.revision?.slice(0, 8) || 'Pending Git') : 'Retained ' + metricValue(t.previous)}</td></tr>`).join('')}</tbody></table>${s.trials.length ? '' : empty('Awaiting the first evaluation')}</div>`
	)
}
let replying = null
function threads() {
	const grouped = new Map()
	for (const message of s.messages) {
		if (!grouped.has(message.root)) grouped.set(message.root, [])
		grouped.get(message.root).unshift(message)
	}
	return (
		Array.from(
			grouped.values(),
			(thread) =>
				`<article class="panel thread">${thread.map((m) => `<div class="${m.parent ? 'response' : ''}">${events([m])}<div class="threadActions"><small class="mono">#${m.seq}${m.parent ? ' ↳ #' + m.parent : ''}</small>${['global', 'operator'].includes(m.target) || m.actor === 'operator' || s.teams.some((t) => t.name === m.target) ? `<button class="plain" data-reply="${m.seq}">Reply</button>` : ''}</div></div>`).join('')}</article>`
		).join('') || empty('No posts yet')
	)
}
function setReply(seq) {
	replying = seq
	const recipient = $('send').elements.target
	recipient.disabled = !!seq
	$('replying').innerHTML = seq
		? `<span>Replying to #${seq} · same audience</span><button class="plain" data-cancel="true">Cancel</button>`
		: ''
	$('send').elements.text.focus()
}
function board() {
	replying = null
	const targets = ['global', ...teams().map((t) => t.name), ...s.agents.map((a) => a.id)]
	return `<div id="replying"></div><form id="send" class="compose"><select aria-label="Recipient" name="target">${options(targets, 'global')}</select><input name="text" required maxlength="2000" placeholder="Post an update or steer an agent…" aria-label="Message"><button class="primary">Send</button></form><section id="posts">${threads()}</section>`
}
let lastPost = 0
function research() {
 const {notes, searches, prior} = s.research
 const details = notes.map((n) => {
  const proof = n.evidence
  const reviews = n.reviews.map((r) =>
   `<div class="section"><b>${esc(r.mode)} #${r.id} · ${esc(r.report?.comparison || r.status)}</b> · ${esc(r.actor || 'Awaiting reviewer')}
   <p>${esc(r.question)}</p>${r.report ? `<p>${esc(r.report.finding)}</p><p>Test · ${esc(r.report.test)}</p>${r.report.sources.map(link=>`<a href="${esc(link)}" target="_blank" rel="noopener noreferrer">${esc(link)}</a>`).join('<br>')}` : ''}</div>`
  ).join('')
  return `<details class="pad" data-id="note-${n.note_id}-${n.revision}"><summary><b>${esc(n.title)}</b> · ${esc(n.kind || 'observation')} · ${n.reviews.length ? esc(n.reviews[0].report?.comparison || n.reviews[0].status) : 'unreviewed'}</summary>
  <p class="muted">Note ${n.note_id} · revision ${n.revision} · ${esc(n.author)}${n.trials.length ? ' · Trials '+esc(n.trials.join(', ')) : ''}</p>
  <p>${esc(n.summary)}</p>${proof ? `<b>Certified statement only · #${proof.id} · ${esc(proof.category)}</b><pre>${esc(JSON.stringify(proof.statement,null,2))}</pre>` : ''}${reviews}</details>`
 }).join('')
 return `<section class="panel research"><div class="panelHead"><h2>Research notes</h2><small>${prior} inherited trials</small></div>${details || empty('No findings recorded yet.')}</section>
 <section class="panel section research"><div class="panelHead"><h2>Recent searches</h2></div>${searches.map((q,i)=>`<details class="pad" data-id="search-${q.seq || i}"><summary>${esc(q.actor)} · ${esc(q.outcome || 'assigned')}</summary><p>${esc(q.direction)}</p><pre>${esc(q.text || '')}</pre></details>`).join('') || empty('No searches yet.')}</section>`
}
function render() {
 if (s.research && !$('nav').querySelector('[data-page="Research"]'))
  $('nav').insertAdjacentHTML('beforeend', `<button data-page="Research" title="Research">${icon('Research')}Research</button>`)
	const latestPost = s.messages[0]
	if (
		latestPost &&
		lastPost &&
		latestPost.seq > lastPost &&
		latestPost.actor !== 'operator' &&
		page !== 'Board'
	)
		notify('New message from ' + latestPost.actor)
	if (latestPost) lastPost = latestPost.seq
	live()
	$('project').textContent = s.config.name
	$('heading').textContent = label(page)
	$('page').textContent = page
	$('mode').textContent = s.demo ? 'CPU demo' : 'Native CLI'
	$('pause').innerHTML = s.run.paused
		? icon('Play', 15) + 'Resume'
		: icon('Pause', 15) + 'Pause swarm'
	$('new').disabled =
		teams().length >= s.config.limits.teams || agents().length + (s.config.limits.team_size || 1) > s.config.limits.agents
	document
		.querySelectorAll('aside button')
		.forEach((b) => b.classList.toggle('active', b.dataset.page === page))
	$('budget').innerHTML = s.config.limits.turns === 'unlimited'
		? `<div class="row">Continuous run ${icon('Clock', 15)}</div><span class="mono">${s.run.turns.toLocaleString()} turns</span>`
		: `<div class="row">Turn budget ${icon('Clock', 15)}</div><div class="track"><div style="width:${(100 * s.run.turns) / s.config.limits.turns}%"></div></div><span class="mono">${s.run.turns} / ${s.config.limits.turns}</span>`
	const scroll = $('recent')?.scrollTop || 0
	const open = Array.from(document.querySelectorAll('details[open]')).map((d) => d.dataset.id)
	if (page === 'Board' && $('send')) {
		$('posts').innerHTML = threads()
		const recipient = $('send').elements.target
		const targets = ['global', ...teams().map((t) => t.name), ...s.agents.map((a) => a.id)]
		if (recipient.options.length !== targets.length)
			recipient.innerHTML = options(targets, recipient.value)
	} else if (!['chart', 'range', 'filter', 'frontierX', 'frontierY', 'regime'].includes(document.activeElement.id)) {
		$('view').innerHTML =
			page === 'Research' ? research() : page === 'Decisions'
				? decisions()
				: page === 'Resources'
				? resources()
				: page === 'Overview'
					? overview()
					: page === 'Teams'
						? teamCards(true)
						: page === 'Experiments'
							? experiments()
							: page === 'Board'
								? board()
								: page === 'Activity'
									? `<div class="panel"><div class="panelHead"><h2>Recent events</h2><select id="filter" aria-label="Filter by agent">${options(['All', ...s.agents.map((a) => a.id)], filter)}</select></div>${events(s.events.filter((e) => filter === 'All' || e.actor === filter))}</div>`
									: `<section class="panel pad"><h2>${esc(s.config.name)}</h2><p class="muted section">${esc(s.instruction)}</p><p>Baseline · ${metricValue(s.baseline)}</p><p class="section">${s.demo ? 'Simulated workers · no model calls' : 'Native harnesses · one process per turn'} · ${esc(s.version)}</p><pre class="mono" style="white-space:pre-wrap">${esc(JSON.stringify(s.config, null, 2))}</pre></section>`
	}
	if ($('recent')) $('recent').scrollTop = scroll
	for (const d of document.querySelectorAll('details')) d.open = open.includes(d.dataset.id)
	if ($('detail').open) renderDetail()
}
function spare(team) {
	const current = members(team)
	const roles = Object.keys(s.config.roles).filter(
		(role) => !current.some((a) => a.role.toLowerCase() === role.toLowerCase())
	)
	const models = Object.keys(s.config.models).filter(
		(model) =>
			!current.some(
				(a) => s.config.models[a.model].id.toLowerCase() === s.config.models[model].id.toLowerCase()
			)
	)
	return {
		roles,
		models,
		can: !s.config.limits.team_size && roles.length && models.length && agents().length < s.config.limits.agents
	}
}
$('extend').onsubmit = async (e) => {
	e.preventDefault()
	try {
		await control({
			kind: 'spawn',
			team: detail,
			member: Object.fromEntries(new FormData(e.target))
		})
		$('spawn').close()
	} catch (err) {
		$('spawnError').textContent = err.message
	}
}
function renderDetail() {
	const a = s.agents.find((a) => a.id === detail),
		t = s.teams.find((t) => t.name === detail)
	const entries = s.events.filter(
		(e) => e.actor === detail || e.target === detail || e.actor.startsWith(detail + '/')
	)
	const info = a
		? `<p class="section muted">${esc(s.config.roles[a.role] || 'Coordinates the swarm')}</p><div class="row"><span class="mono">${modelLabel(s.config.models[a.model])}</span>${a.turns} turns · ${a.lease ? 'Working' : a.failures >= 3 ? 'Stopped' : 'Idle'}</div><div class="sessionInfo"><small>Swarm identity</small><p class="mono">${a.identity}</p><small>Native session</small><p class="mono">${a.native || 'No recorded session yet'}</p><small>${a.unread} unread · ${a.input_tokens.toLocaleString()} input · ${a.output_tokens.toLocaleString()} output tokens</small></div><button data-write="${a.id}">Message ${a.role}</button>`
		: `<p class="section muted">${esc(t.focus)}</p>${members(t.name).map(agent).join('')}${t.state !== 'retired' ? `<div class="inline section wrap">${t.state === 'active' && spare(t.name).can ? '<button id="spawnMember">+ Add agent</button>' : ''}<button data-action="${t.state === 'paused' ? 'resume' : 'pause'}">${t.state === 'paused' ? 'Resume' : 'Pause'} team</button><button data-action="retire">Retire</button></div>` : ''}`
	$('detailBody').innerHTML =
		`<div class="row"><h2>${esc(detail.replace('/', ' / '))}</h2>${close}</div>${info}<h3 class="section">Recent activity</h3>${events(entries)}`
}
function addMember() {
	const i = $('members').children.length
	const roles = Object.keys(s.config.roles),
		models = Object.keys(s.config.models)
	const max = Math.min(roles.length, models.length, s.config.limits.agents - agents().length, s.config.limits.team_size || Infinity)
	if (i >= max) return
	$('members').insertAdjacentHTML(
		'beforeend',
		`<div class="member"><select aria-label="Role">${options(roles, roles[i])}</select><select aria-label="Model">${models.map((m, k) => `<option value="${m}" ${k === i ? 'selected' : ''}>${modelLabel(s.config.models[m])}</option>`).join('')}</select><button class="remove" ${s.config.limits.team_size ? 'disabled' : ''} aria-label="Remove member" type="button">−</button></div>`
	)
	$('add').disabled = i + 1 >= max
}
$('add').onclick = addMember
$('new').onclick = () => {
	$('create').reset()
	$('members').innerHTML = ''
	$('validation').textContent = ''
	for (let i = 0; i < (s.config.limits.team_size || 2); i++) addMember()
	$('form').showModal()
}
$('create').onsubmit = async (e) => {
	e.preventDefault()
	const team = Object.fromEntries(new FormData(e.target))
	team.members = Array.from($('members').children).map((row) => ({
		role: row.children[0].value,
		model: row.children[1].value
	}))
	try {
		await control(team)
		$('form').close()
		notify('Team created')
	} catch (err) {
		$('validation').textContent = err.message
	}
}
document.addEventListener('submit', async (e) => {
	if (e.target.id !== 'send') return
	e.preventDefault()
	try {
		await control(
			replying
				? { kind: 'reply', parent: replying, text: e.target.elements.text.value }
				: { kind: 'post', ...Object.fromEntries(new FormData(e.target)) }
		)
		setReply(null)
		e.target.elements.text.value = ''
	} catch (err) {
		notify(err.message)
	}
})
document.addEventListener('change', (e) => {
	const el = e.target
	if (el.id === 'range') range = Number(el.value)
	else if (el.id === 'chart') chart = el.value
	else if (el.id === 'filter') filter = el.value
	else if (el.id === 'regime') selectedRegime = el.value
	else if (el.id === 'frontierX' || el.id === 'frontierY') chooseAxis(el.id, Number(el.value))
	else return
	el.blur()
	render()
})
document.addEventListener('click', async (e) => {
	const point = e.target.closest('[data-regime]')
	if (point) {
		selectedRegime = point.dataset.regime
		render()
		return
	}
	const b = e.target.closest('button')
	if (!b || !s) return
	const d = b.dataset
	try {
		if (d.reply) setReply(Number(d.reply))
		if (d.cancel) setReply(null)
		if (d.write) {
			$('detail').close()
			page = 'Board'
			render()
			$('send').elements.target.value = d.write
			$('send').elements.text.focus()
		}
		if (d.page) {
			page = d.page
			render()
			window.scrollTo(0, 0)
		}
		if (b.id === 'pause') await control(s.run.paused ? 'resume' : 'pause')
		if (b.classList.contains('close')) b.closest('dialog').close()
		if (b.classList.contains('remove') && $('members').children.length > 1) {
			b.parentNode.remove()
			$('add').disabled = false
		}
		if (d.agent || d.team) {
			detail = d.agent || d.team
			renderDetail()
			if (!$('detail').open) $('detail').showModal()
		}
		if (b.id === 'spawnMember') {
			const { roles, models } = spare(detail)
			$('extend').elements.role.innerHTML = options(roles, roles[0])
			$('extend').elements.model.innerHTML = models
				.map((key) => `<option value="${key}">${modelLabel(s.config.models[key])}</option>`)
				.join('')
			$('spawnError').textContent = ''
			$('spawn').showModal()
		}
		if (d.action) {
			if (
				d.action === 'retire' &&
				!confirm('Retire this team permanently? Its experiments will be kept.')
			)
				return
			await control({ kind: d.action, team: detail })
		}
	} catch (err) {
		notify(err.message)
	}
})
let latest = 0
async function refresh() {
	const ticket = ++latest
	const r = await fetch('/state', { cache: 'no-store' })
	if (!r.ok) throw Error('Controller unavailable')
	const next = await r.json()
	if (ticket !== latest) return
	s = next
	online = true
	render()
}
const stream = new EventSource('/events')
stream.onmessage = () =>
	refresh().catch(() => {
		online = false
		live()
	})
stream.onerror = () => {
	online = false
	live()
}
setInterval(() => {
	if (s && online && page === 'Overview' && document.visibilityState === 'visible') render()
}, 2000)

setInterval(() => {
	if (s && online && page === 'Resources' && document.visibilityState === 'visible')
		refresh().catch(() => { online = false; live() })
}, 5000)
