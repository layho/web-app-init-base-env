export function hostState(value) {
  return ({online:{label:'在线',color:'success'},stale:{label:'心跳过期',color:'warning'},never_seen:{label:'尚未连接',color:'default'}})[value] ?? {label:'状态未知',color:'default'}
}
export function serviceState(value) {
  return ({running:{label:'运行中',color:'success'},loaded_idle:{label:'已加载 · 空闲',color:'blue'},last_exit_failed:{label:'最近退出异常',color:'error'},not_visible:{label:'当前域不可见',color:'default'},unsupported:{label:'平台不支持',color:'default'},unknown:{label:'状态未知',color:'warning'}})[value] ?? {label:'状态未知',color:'warning'}
}
export function serviceCounts(services) {
  if (!services?.length) return null
  const counts = {running:0,idle:0,abnormal:0}
  for (const {state} of services) {
    switch (state) {
      case 'not_visible': break
      case 'running': counts.running++; break
      case 'loaded_idle': counts.idle++; break
      default: counts.abnormal++
    }
  }
  return counts
}
export function capabilityLabel(value) {
  switch (value) {
    case 'host.health': return '宿主机健康检查'
    case 'service.inventory': return '服务清单'
    case 'agent.snapshot': return 'Agent 状态快照'
    default: return '未知能力'
  }
}
export function diskView(disk) {
  if (!disk || ![disk.total_bytes,disk.used_bytes,disk.free_bytes].every(Number.isFinite) ||
      disk.total_bytes <= 0 || disk.used_bytes < 0 || disk.free_bytes < 0 ||
      Math.max(disk.used_bytes,disk.free_bytes) > disk.total_bytes) return null
  return {percent:Math.round(100*disk.used_bytes/disk.total_bytes),free:(disk.free_bytes/2**30).toFixed(1),total:(disk.total_bytes/2**30).toFixed(1)}
}

function finite(value) {
  return typeof value === 'number' && Number.isFinite(value)
}

function percentText(value) {
  if (!finite(value) || value < 0 || value > 100) return null
  return {text: value.toFixed(1) + '%', bar: Math.round(value)}
}

function rate(value) {
  if (!finite(value) || value < 0) return null
  if (value >= 1048576) return (value / 1048576).toFixed(1) + ' MiB/s'
  if (value >= 1024) return (value / 1024).toFixed(1) + ' KiB/s'
  return Math.round(value) + ' B/s'
}

export function resourceCards(sample) {
  const reading = sample == null
  const blocked = typeof sample?.blocked === 'string' && sample.blocked ? sample.blocked : ''
  const address = value => reading ? '正在读取' : blocked ||
    (typeof value === 'string' && value ? value : '暂不可用')
  function card(label, part, accept) {
    const fieldError = typeof part?.error === 'string' && part.error ? part.error : ''
    const error = reading ? '正在读取宿主资源' : (fieldError || blocked)
    if (error) return {label, value: error, percent: null, detail: '', failed: true}
    const formatted = accept(part)
    if (!formatted) return {label, value: '采样结果无效', percent: null, detail: '', failed: true}
    return {label, value: formatted.value, percent: formatted.percent, detail: formatted.detail, failed: false}
  }
  return {
    observedAt: typeof sample?.observed_at === 'string' ? sample.observed_at : null,
    localIp: address(sample?.local_ip),
    publicIp: address(sample?.public_ip),
    note: '采集来自本机 macOS 接口，不是 Docker',
    expired: false,
    cards: [
      card('CPU 使用率', sample?.cpu, cpu => {
        const pct = percentText(cpu.percent)
        if (!pct) return null
        return {value: pct.text, percent: pct.bar, detail: finite(cpu.cores) && cpu.cores > 0 ? cpu.cores + ' 核' : ''}
      }),
      card('内存使用', sample?.memory, mem => {
        const pct = percentText(mem.percent)
        if (!pct || !finite(mem.total_bytes) || !finite(mem.used_bytes) || mem.total_bytes <= 0 || mem.used_bytes < 0 || mem.used_bytes > mem.total_bytes) return null
        return {value: pct.text, percent: pct.bar, detail: `已用 ${(mem.used_bytes/2**30).toFixed(1)} / ${(mem.total_bytes/2**30).toFixed(1)} GiB · 活动 + 联动 + 压缩器`}
      }),
      card('磁盘剩余', sample?.disk, disk => {
        const view = diskView(disk)
        if (!view || disk.path !== '/') return null
        return {value: view.free + ' GiB', percent: view.percent, detail: `总容量 ${view.total} GiB · /`}
      }),
      card('系统负载', sample?.load, load => {
        if (![load.one, load.five, load.fifteen].every(n => finite(n) && n >= 0)) return null
        const cores = sample?.cpu?.cores
        const percent = finite(cores) && cores > 0 ? Math.min(100, Math.round(100 * load.one / cores)) : null
        const relative = finite(cores) && cores > 0 ? ` · 相对 ${cores} 核` : ''
        return {value: Number(load.one).toFixed(2), percent, detail: `1/5/15 分钟 ${Number(load.one).toFixed(2)} / ${Number(load.five).toFixed(2)} / ${Number(load.fifteen).toFixed(2)}${relative}`}
      }),
      card('运行时间', sample?.uptime, up => {
        if (!finite(up.seconds) || up.seconds < 0) return null
        const whole = Math.floor(up.seconds)
        const days = Math.floor(whole / 86400)
        const hours = Math.floor((whole % 86400) / 3600)
        const minutes = Math.floor((whole % 3600) / 60)
        return {value: days ? `${days}天 ${hours}小时` : hours ? `${hours}小时 ${minutes}分` : `${minutes}分`, percent: null, detail: '自本次开机'}
      }),
      card('网络速率', sample?.network, net => {
        const rx = rate(net.rx_bytes_per_sec)
        const tx = rate(net.tx_bytes_per_sec)
        if (!rx || !tx) return null
        const names = Array.isArray(net.interfaces) ? net.interfaces.filter(name => typeof name === 'string') : []
        return {value: `↓ ${rx} ↑ ${tx}`, percent: null, detail: names.length ? names.join(' ') : '物理网卡'}
      }),
    ],
  }
}

export function nextResourceView(current, outcome) {
  if (outcome && outcome.sample) return {...resourceCards(outcome.sample), expired: false}
  const message = outcome && typeof outcome.error === 'string' && outcome.error ? outcome.error : '请求失败'
  if (current && current.observedAt) {
    if (current.expired) return current
    return {
      ...current,
      expired: true,
      cards: (current.cards || []).map(card => ({
        ...card,
        failed: true,
        detail: card.detail ? card.detail + ' · 已过期' : '已过期',
      })),
    }
  }
  return {...resourceCards({blocked: message}), expired: false}
}
