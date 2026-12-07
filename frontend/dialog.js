// === ВКЛАДКА «ДИАЛОГ»: ESP32 -> STT -> LLM -> TTS -> ESP32 ===
let dialogPollTimer = null;

const DIALOG_STATES = {
    idle: 'ожидание', listening: 'слушаю гостя', transcribing: 'распознаю речь',
    thinking: 'думает qwen', speaking: 'говорю', stopping: 'останавливаю'
};

function initDialog() {
    try {
        const saved = localStorage.getItem('dlgEsp32Url');
        if (saved) document.getElementById('dlgEsp32Url').value = saved;
    } catch (e) { /* localStorage недоступен */ }
    refreshDialogStatus();
    dialogPollTimer = setInterval(refreshDialogStatus, 700);
}

function stopDialogPolling() {
    if (dialogPollTimer) clearInterval(dialogPollTimer);
    dialogPollTimer = null;
}

function dialogEsp32Url() {
    const v = (document.getElementById('dlgEsp32Url')?.value || '').trim();
    try { localStorage.setItem('dlgEsp32Url', v); } catch (e) { /* ignore */ }
    return v || null;
}

async function dialogStart() {
    const r = await fetch('/dialog/start', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ esp32_url: dialogEsp32Url() })
    });
    const d = await r.json();
    if (!d.started) updateStatus('Диалог уже идет', 'error');
    renderDialog(d);
}

async function dialogStop() {
    renderDialog(await (await fetch('/dialog/stop', { method: 'POST' })).json());
}

async function refreshDialogStatus() {
    try {
        const r = await fetch('/dialog/status');
        renderDialog(await r.json());
    } catch (e) {
        const el = document.getElementById('dlgError');
        if (el) el.textContent = 'Сервер недоступен: ' + e.message;
    }
}

async function dialogHealth() {
    const out = document.getElementById('dlgHealth');
    out.textContent = 'Проверяю...';
    try {
        const d = await (await fetch('/dialog/health')).json();
        const llm = d.llm.ok ? `OK (${d.llm.model}${d.llm.loaded ? ', в памяти' : ', не загружена'})` : 'ОШИБКА: ' + d.llm.error;
        const esp = d.esp32.ok ? `OK, динамик: ${d.esp32.player.state}` : 'ОШИБКА: ' + d.esp32.error;
        out.textContent = `Ollama ${d.llm.url}: ${llm}\nESP32 ${d.esp32.url}: ${esp}`;
    } catch (e) {
        out.textContent = 'Ошибка: ' + e.message;
    }
}

async function dialogAsk() {
    const out = document.getElementById('dlgAskResult');
    const play = document.getElementById('dlgAskPlay').checked;
    out.textContent = 'qwen думает...';
    try {
        const r = await fetch('/dialog/ask', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                text: document.getElementById('dlgAskText').value,
                play, return_audio: !play, esp32_url: dialogEsp32Url()
            })
        });
        const d = await r.json();
        if (!r.ok) throw new Error(d.detail || r.status);
        out.innerHTML = '';
        const p = document.createElement('p');
        p.textContent = `«${d.reply}» — LLM ${d.llm_s} с, TTS ${d.tts_s} с, звук ${d.audio_s} с` + (d.send_s !== undefined ? `, отправка ${d.send_s} с` : '');
        out.appendChild(p);
        if (d.audio_wav_base64) {
            const audio = document.getElementById('audioPlayer');
            audio.src = 'data:audio/wav;base64,' + d.audio_wav_base64;
            audio.play();
        }
    } catch (e) {
        out.textContent = 'Ошибка: ' + e.message;
    }
}

function renderDialog(d) {
    const stateEl = document.getElementById('dlgState');
    if (!stateEl) return;
    stateEl.textContent = (DIALOG_STATES[d.state] || d.state) + (d.running ? '' : (d.ended_reason ? ` (завершен: ${d.ended_reason})` : ''));
    document.getElementById('dlgError').textContent = d.last_error ? 'Ошибка: ' + d.last_error : '';
    document.getElementById('dlgStartBtn').disabled = d.running;
    updateStatus(d.running ? 'Диалог: ' + (DIALOG_STATES[d.state] || d.state) : 'Готов к работе', d.running ? 'playing' : null);

    const log = document.getElementById('dlgLog');
    if (!d.log || !d.log.length) return;
    if (log.dataset.count === String(d.log.length) && log.dataset.last === d.log[d.log.length - 1].t) return;
    log.dataset.count = d.log.length;
    log.dataset.last = d.log[d.log.length - 1].t;
    log.innerHTML = '';
    const styles = {
        guest: ['🧑 Гость', 'border-emerald-500/30'], assistant: ['🚪 Дверь', 'border-indigo-500/30'],
        vad: ['🎙 Микрофон', 'border-slate-600'], error: ['⚠ Ошибка', 'border-rose-500/50'], system: ['ℹ', 'border-slate-700']
    };
    const skip = new Set(['t', 'kind', 'text']);
    for (const item of d.log) {
        const [label, border] = styles[item.kind] || [item.kind, 'border-slate-700'];
        const row = document.createElement('div');
        row.className = `bg-slate-900/70 border ${border} rounded-lg p-2.5`;
        const head = document.createElement('div');
        head.className = 'flex justify-between text-[11px] text-slate-400';
        head.innerHTML = `<span class="font-medium"></span><span class="font-mono"></span>`;
        head.children[0].textContent = label;
        head.children[1].textContent = item.t;
        const text = document.createElement('div');
        text.className = 'text-slate-200 mt-1';
        text.textContent = item.text;
        const meta = Object.entries(item).filter(([k]) => !skip.has(k)).map(([k, v]) => `${k}=${v}`).join('  ');
        row.append(head, text);
        if (meta) {
            const m = document.createElement('div');
            m.className = 'text-[10px] text-slate-500 font-mono mt-1';
            m.textContent = meta;
            row.append(m);
        }
        log.prepend(row);
    }
}
