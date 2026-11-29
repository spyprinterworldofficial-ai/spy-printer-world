import { Router } from 'express';
import { supabase } from '../db/supabaseAdmin.js';
import { isUuid, requireSuperAdmin } from '../middleware/access.js';

// "Update printer software" (super admin only). The Pis do the work: each one hears its request, pulls the
// latest code from GitHub, tests it, restarts when idle and reports back (pi/remote_update.py).
const router = Router();
router.use(requireSuperAdmin);

const serverError = (res, where, err) => {
  console.error(`[updates:${where}]`, err.message || err);
  return res.status(500).json({ error: 'Something went wrong. Please try again.' });
};

// GET /updates — every printer: institute, code version, online, latest update (status + message)
router.get('/', async (_req, res) => {
  try {
    const [{ data: rows, error }, { data: printers, error: pErr }, { data: institutes, error: iErr }] = await Promise.all([
      supabase.from('printer_update_status').select('*'),
      supabase.from('printers').select('id, institute_id'),
      supabase.from('institutes').select('id, name'),
    ]);
    if (error) throw error;
    if (pErr) throw pErr;
    if (iErr) throw iErr;

    const inst = Object.fromEntries(institutes.map((i) => [i.id, i.name]));
    const instOf = Object.fromEntries(printers.map((p) => [p.id, inst[p.institute_id] || '']));
    const out = rows.map((r) => ({ ...r, institute: instOf[r.printer_id] || '' }));
    out.sort((a, b) => a.institute.localeCompare(b.institute) || (a.name || '').localeCompare(b.name || ''));
    res.json(out);
  } catch (err) {
    serverError(res, 'list', err);
  }
});

// POST /updates  {}  = every printer;  { printerIds: [...] } = only these.
// Printers that already have an update running are skipped. Returns how many were asked.
router.post('/', async (req, res) => {
  try {
    const { printerIds } = req.body || {};
    if (printerIds !== undefined && (!Array.isArray(printerIds) || !printerIds.every(isUuid))) {
      return res.status(400).json({ error: 'printerIds must be a list of printer ids' });
    }
    const { data, error } = await supabase.rpc('request_printer_update', {
      p_printer_ids: printerIds?.length ? printerIds : null,
      p_requested_by: req.admin.username,
    });
    if (error) throw error;
    console.log(`[updates] ${req.admin.username} asked ${data} printer(s) to update`);
    res.json({ requested: data });
  } catch (err) {
    serverError(res, 'request', err);
  }
});

export default router;
