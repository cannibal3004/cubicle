'use client';

import React, { useCallback, useEffect, useState } from 'react';
import { FiX } from 'react-icons/fi';
import { fetchBotMounts, saveBotMounts, startComputer, stopComputer } from '../lib/api';

const MAX_MOUNTS = 8;
const fieldClass =
  'bg-[#1b1b1f] border border-[#2e2e34] rounded-lg px-2.5 py-1.5 text-[11px] text-zinc-200 placeholder-zinc-500 focus:outline-none focus:border-zinc-400';

// A saved folder as the form edits it: which allowed root, and the part below it.
function toRow(mount, roots) {
  const host = mount.host_path || '';
  const root = roots.filter((r) => host === r || host.startsWith(`${r}/`)).sort((a, b) => b.length - a.length)[0] || '';
  return { name: mount.name || '', root, sub: root ? host.slice(root.length).replace(/^\//, '') : host, writable: Boolean(mount.writable) };
}

function toMount(row) {
  const sub = row.sub.trim().replace(/^\/+|\/+$/g, '');
  return { name: row.name.trim().toLowerCase(), host_path: row.root ? (sub ? `${row.root}/${sub}` : row.root) : row.sub.trim(), writable: row.writable };
}

// Server folders in the bot's computer, at /mnt/<name>. An admin sets them on a bot of their own,
// from the host folders the server's .env allows; anyone else with the bot sees which it has.
export default function BotMountsSection({ botId }) {
  const [data, setData] = useState(null);
  const [rows, setRows] = useState([]);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [note, setNote] = useState('');

  const take = useCallback((result) => {
    setData(result);
    setRows((result.mounts || []).map((m) => toRow(m, result.roots || [])));
  }, []);
  const load = useCallback(() => {
    fetchBotMounts(botId)
      .then(take)
      .catch((err) => setError(err?.message || 'Could not load the server folders.'));
  }, [botId, take]);
  useEffect(load, [load]);

  if (!data) return <p className="text-[11px] text-zinc-500">{error || 'Loading…'}</p>;
  const roots = data.roots || [];
  const saved = (data.mounts || []).map((m) => toRow(m, roots));
  const dirty = JSON.stringify(rows.map(toMount)) !== JSON.stringify(saved.map(toMount));
  const change = (index, patch) => setRows((current) => current.map((row, i) => (i === index ? { ...row, ...patch } : row)));

  const save = async () => {
    setBusy('save');
    setError('');
    setNote('');
    try {
      const result = await saveBotMounts(botId, rows.map(toMount));
      take(result);
      setNote(result.restart_needed ? '' : 'Saved. The computer gets them at its next start.');
    } catch (err) {
      setError(err?.message || 'Could not save the server folders.');
    } finally {
      setBusy('');
    }
  };

  const restart = async () => {
    setBusy('restart');
    setError('');
    setNote('');
    try {
      await stopComputer(botId);
      await startComputer(botId);
      setNote('The computer restarted with its server folders.');
    } catch (err) {
      setError(err?.message || 'Could not restart the computer.');
    } finally {
      setBusy('');
      load();
    }
  };

  if (!data.can_edit) {
    return (
      <div className="space-y-1.5">
        {(data.mounts || []).map((m) => (
          <div key={m.name} className="text-xs font-mono text-zinc-200">
            {m.path} <span className="font-sans text-[11px] text-zinc-500">· {m.writable ? 'read and write' : 'read-only'}</span>
          </div>
        ))}
        {!data.mounts?.length && <p className="text-[11px] text-zinc-600">None.</p>}
        <p className="text-[11px] text-zinc-500">Only an admin who owns this bot can give it folders from the server.</p>
      </div>
    );
  }

  return (
    <div className="space-y-2">
      {!roots.length && (
        <p className="text-[11px] text-amber-200/90 leading-relaxed">
          This server allows no folders yet. List the host folders that may be handed out in COMPUTER_MOUNT_ROOTS in the server&apos;s
          .env (comma-separated, e.g. /mnt/user/media,/mnt/user/backups) and restart the API.
        </p>
      )}
      {rows.map((row, index) => {
        const status = data.mounts?.[index];
        return (
          <div key={index} className="rounded-xl border border-[#2e2e34] bg-[#141417] px-3 py-2 space-y-1.5">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-[11px] font-mono text-zinc-500">/mnt/</span>
              <input
                value={row.name}
                onChange={(e) => change(index, { name: e.target.value.toLowerCase().replace(/[^a-z0-9_-]/g, '') })}
                placeholder="media"
                maxLength={32}
                className={`${fieldClass} w-28 font-mono`}
                aria-label="Name in the computer"
              />
              <span className="text-[11px] text-zinc-500">is</span>
              <select value={row.root} onChange={(e) => change(index, { root: e.target.value })} className={`${fieldClass} font-mono`} aria-label="Allowed folder">
                {!row.root && <option value="">(not an allowed folder)</option>}
                {roots.map((root) => (
                  <option key={root} value={root}>
                    {root}
                  </option>
                ))}
              </select>
              <span className="text-[11px] font-mono text-zinc-500">/</span>
              <input
                value={row.sub}
                onChange={(e) => change(index, { sub: e.target.value })}
                placeholder="subfolder (optional)"
                className={`${fieldClass} flex-1 min-w-[8rem] font-mono`}
                aria-label="Folder inside it"
              />
              <button type="button" onClick={() => setRows((current) => current.filter((_, i) => i !== index))} className="p-1 text-zinc-500 hover:text-rose-300" title="Remove">
                <FiX />
              </button>
            </div>
            <div className="flex items-center gap-3">
              <label className="flex items-center gap-1.5 text-[11px] text-zinc-300 cursor-pointer">
                <input type="checkbox" checked={row.writable} onChange={(e) => change(index, { writable: e.target.checked })} className="accent-amber-400" />
                Writable
              </label>
              <span className="text-[10px] text-zinc-500">
                {row.writable ? 'The bot can change and delete files here; its write_file and edit_file always ask first.' : 'Read-only: nothing in it can be changed from the computer.'}
              </span>
              {status && !status.active && !dirty && (
                <span className="ml-auto text-[10px] text-amber-200/90">Not given: outside the allowed folders now</span>
              )}
            </div>
          </div>
        );
      })}
      {!rows.length && <p className="text-[11px] text-zinc-600">None.</p>}
      <div className="flex items-center gap-2">
        {rows.length < MAX_MOUNTS && roots.length > 0 && (
          <button
            type="button"
            onClick={() => setRows((current) => [...current, { name: '', root: roots[0], sub: '', writable: false }])}
            className="text-[11px] text-zinc-400 hover:text-white"
          >
            + Add a folder
          </button>
        )}
        {dirty && (
          <>
            <button type="button" disabled={!!busy} onClick={() => setRows(saved)} className="ml-auto px-2.5 py-1 text-[11px] rounded-lg text-zinc-300 hover:text-white disabled:opacity-40">
              Discard
            </button>
            <button type="button" disabled={!!busy} onClick={save} className="px-2.5 py-1 rounded-lg text-[11px] bg-zinc-100 text-black hover:bg-white disabled:opacity-40">
              {busy === 'save' ? 'Saving…' : 'Save folders'}
            </button>
          </>
        )}
      </div>
      {data.restart_needed && !dirty && (
        <div className="flex items-center gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2">
          <span className="text-[11px] text-amber-200 flex-1">
            The computer is running with its old folders. Docker adds folders only when it starts: restart it now, or they apply at its next start.
          </span>
          <button type="button" disabled={!!busy} onClick={restart} className="px-2.5 py-1 rounded-lg text-[11px] bg-amber-400 text-black hover:bg-amber-300 disabled:opacity-40 shrink-0">
            {busy === 'restart' ? 'Restarting…' : 'Restart computer'}
          </button>
        </div>
      )}
      {error && <p className="text-[11px] text-rose-400">{error}</p>}
      {note && <p className="text-[11px] text-emerald-300/90">{note}</p>}
    </div>
  );
}
