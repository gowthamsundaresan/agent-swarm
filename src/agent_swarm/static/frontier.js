let xAxis = 0, yAxis = 1, selectedRegime = ''

function chooseAxis(axis, index) {
	if (axis === 'frontierX') {
		if (index === yAxis) yAxis = xAxis
		xAxis = index
	} else {
		if (index === xAxis) xAxis = yAxis
		yAxis = index
	}
}

function constraints(task) {
	const limits = task.constraints || []
	const symbols = { '<=': '≤', '>=': '≥' }
	return limits.length ? `<div class="constraints">${limits.map((c) =>
		`<span>${esc(c.name)} ${esc(symbols[c.op] || c.op)} ${esc(c.limit)} ${esc(c.unit)}</span>`
	).join('')}</div>` : ''
}

function plotScale(values, start, end) {
	const low = Math.min(...values), high = Math.max(...values)
	const extent = Math.max(Math.abs(low), Math.abs(high)) || 1
	const pos = (v) => low === high ? (start + end) / 2 :
		start + (end - start) * ((v / extent - low / extent) / (high / extent - low / extent))
	const ticks = low === high ? [low] : [low, low / 2 + high / 2, high]
	return {pos, ticks}
}

function frontier(report) {
	if (!report?.frontier) return ''
	const {objectives, points} = report.frontier
	const names = new Map(report.tasks.map(t => [t.key, t.title]))
	const display = key => names.get(key) === key ? key : names.get(key) + ' · ' + key
	const label = o => `${o.label || o.field}${o.unit ? ' (' + o.unit + ')' : ''} · ${o.direction === 'max' ? 'higher' : 'lower'} is better`
	const axis = (id, index, text) => `<label>${text}<select id="${id}" aria-label="${text} axis">${objectives.map((o,i) =>
		`<option value="${i}" ${index === i ? 'selected' : ''}>${esc(label(o))}</option>`).join('')}</select></label>`
	const onFront = points.filter(p => !p.dominated_by.length)
	const selected = points.find(p => p.key === selectedRegime) || onFront[0]
	const x = plotScale(points.map(p => p.values[xAxis]), 85, 602)
	const y = plotScale(points.map(p => p.values[yAxis]), 201, 22)
	const xy = p => [x.pos(p.values[xAxis]), y.pos(p.values[yAxis])]
	const tick = v => Number(v.toPrecision(4)).toString()
	const line = objectives.length === 2 ? `<polyline points="${onFront.slice().sort((a,b) => a.values[xAxis]-b.values[xAxis]).map(p => xy(p).join(',')).join(' ')}" fill="none" stroke="var(--green)" stroke-width="1.5"/>` : ''
	const dots = [...points].sort((a,b) => Number(a === selected) - Number(b === selected) || Number(!a.dominated_by.length) - Number(!b.dominated_by.length))
	const matrix = `<svg viewBox="0 0 640 244" role="img" aria-label="Current regime results. Green points are on the observed Pareto frontier.">
		${x.ticks.map(v => `<path d="M${x.pos(v)} 12V211"/><text x="${x.pos(v)}" y="234" text-anchor="middle">${tick(v)}</text>`).join('')}
		${y.ticks.map(v => `<path d="M74 ${y.pos(v)}H614"/><text x="66" y="${y.pos(v)+4}" text-anchor="end">${tick(v)}</text>`).join('')}
		${line}
		${dots.map(p => {
			const [cx, cy] = xy(p)
			return `<circle data-regime="${esc(p.key)}" cx="${cx}" cy="${cy}" r="${p === selected ? 8 : 5}" stroke="${p === selected ? 'white' : 'var(--panel)'}" stroke-width="2" fill="${p.dominated_by.length ? 'var(--muted)' : 'var(--green)'}"><title>${esc(names.get(p.key))} · ${p.values[xAxis]}, ${p.values[yAxis]}</title></circle>`
		}).join('')}</svg>`
	const status = p => p.dominated_by.length ? 'Dominated by ' + p.dominated_by.map(k => names.get(k)).join(', ') : 'On the observed frontier'
	return `<section class="panel frontier"><div class="panelHead"><h2>Pareto frontier</h2><span class="pill">${onFront.length} of ${points.length} regimes</span></div>
		<div class="frontierBody"><div><div class="axes">${axis('frontierX',xAxis,'X')}${axis('frontierY',yAxis,'Y')}</div>
		${matrix}<small>Each point is a current winner or unbeaten baseline. Green means no other point matches or beats it on every objective while doing better on at least one.</small></div>
		<div class="regimeDetail"><label>Inspect regime<select id="regime">${points.map(p => `<option value="${esc(p.key)}" ${p === selected ? 'selected' : ''}>${esc(display(p.key))}</option>`).join('')}</select></label>
		<p class="${selected.dominated_by.length ? 'muted' : 'green'}">${esc(status(selected))}</p>
		${objectives.map((o,i) => `<div class="reading"><span>${esc(o.label || o.field)}</span><b>${esc(selected.values[i])} ${esc(o.unit)}</b></div>`).join('')}</div></div></section>`
}
