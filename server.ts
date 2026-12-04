import 'dotenv/config';
import express from 'express';
import fs from 'fs';
import path from 'path';
import { createServer as createViteServer } from 'vite';
import {
  addOrUpdateUserAccount,
  authenticateCredentials,
  deleteUserAccount,
  getAuthStatus,
  listUsersForAdmin,
  requireAdmin,
  requireAuth,
  setupInitialAdmin,
  triggerServerReboot,
  updateAdminCredentials,
  type AuthedRequest,
} from './server/auth.ts';
import { buildDeliveryAdvicePdf } from './server/pdfGenerator.ts';
import { parseOrderPdf } from './server/pdfParser.ts';
import {
  adviceExists,
  createBackupZip,
  deleteAdvice,
  deleteMergedOrder,
  deliveredByOrderMap,
  findOrdersByNumber,
  listAdvices,
  listMergedOrders,
  remainingForOrder,
  removeOrderSource,
  restoreBackupZip,
  saveAdvice,
  saveOrderDocument,
  updateMergedOrderManual,
} from './server/store.ts';
import type { DeliveryAdviceRecord, OrderHeader, OrderItem } from './server/types.ts';

async function startServer() {
  const app = express();
  const PORT = Number(process.env.PORT) || 3000;

  app.use(express.json({ limit: '50mb' }));

  // ---------------- Auth Routes ----------------
  app.get('/api/auth/status', (_req, res) => {
    res.json(getAuthStatus());
  });

  app.post('/api/auth/setup', (req, res) => {
    try {
      const { adminName, adminPassword } = req.body as {
        adminName?: string;
        adminPassword?: string;
      };
      setupInitialAdmin(adminName || '', adminPassword || '');
      res.json({ ok: true, ...getAuthStatus() });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Setup failed' });
    }
  });

  app.post('/api/auth/login', (req, res) => {
    const status = getAuthStatus();
    if (status.needsSetup) {
      res.status(400).json({ error: 'Please complete initial password setup first.' });
      return;
    }
    const { name, password } = req.body as {
      name?: string;
      password?: string;
    };
    const result = authenticateCredentials(name || '', password || '');
    if (!result) {
      res.status(401).json({ error: 'Invalid name or password.' });
      return;
    }
    res.json(result);
  });

  app.get('/api/auth/me', requireAuth, (req: AuthedRequest, res) => {
    res.json({ user: req.authUser, ...getAuthStatus() });
  });

  // Admin User & Password Management
  app.get('/api/admin/users', requireAuth, requireAdmin, (_req, res) => {
    res.json({ ...listUsersForAdmin(), ...getAuthStatus() });
  });

  app.post('/api/admin/users', requireAuth, requireAdmin, (req, res) => {
    try {
      const { name, password } = req.body as { name?: string; password?: string };
      addOrUpdateUserAccount(name || '', password || '', true);
      res.json({ ok: true, ...listUsersForAdmin(), ...getAuthStatus() });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to create user' });
    }
  });

  app.put('/api/admin/users/:name/password', requireAuth, requireAdmin, (req, res) => {
    try {
      const { password } = req.body as { password?: string };
      addOrUpdateUserAccount(req.params.name, password || '', false);
      res.json({ ok: true, ...listUsersForAdmin(), ...getAuthStatus() });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to update password' });
    }
  });

  app.delete('/api/admin/users/:name', requireAuth, requireAdmin, (req, res) => {
    try {
      deleteUserAccount(req.params.name);
      res.json({ ok: true, ...listUsersForAdmin(), ...getAuthStatus() });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to remove user' });
    }
  });

  app.post('/api/admin/passwords', requireAuth, requireAdmin, (req, res) => {
    try {
      const { adminName, adminPassword } = req.body as { adminName?: string; adminPassword?: string };
      updateAdminCredentials(adminName, adminPassword);
      res.json({ ok: true, ...listUsersForAdmin() });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Could not update Admin credentials' });
    }
  });

  app.post('/api/admin/reboot', requireAuth, requireAdmin, (_req, res) => {
    const bootGeneration = triggerServerReboot();
    res.json({ ok: true, bootGeneration });
  });

  // ---------------- PDF Parsing ----------------
  // Quick Delivery Advice PDF parse (accessible by both User & Admin)
  app.post('/api/pdf/parse-quick', requireAuth, async (req, res) => {
    try {
      const { base64 } = req.body as { base64?: string };
      if (!base64) {
        res.status(400).json({ error: 'Missing PDF data' });
        return;
      }
      const buffer = Buffer.from(base64, 'base64');
      const parsed = await parseOrderPdf(buffer);
      res.json(parsed);
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to parse PDF' });
    }
  });

  // Orders Database PDF parse (Admin only)
  app.post('/api/pdf/parse-db', requireAuth, requireAdmin, async (req, res) => {
    try {
      const { base64 } = req.body as { base64?: string };
      if (!base64) {
        res.status(400).json({ error: 'Missing PDF data' });
        return;
      }
      const buffer = Buffer.from(base64, 'base64');
      const parsed = await parseOrderPdf(buffer);
      res.json(parsed);
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to parse PDF' });
    }
  });

  // ---------------- Orders Search (User & Admin for Make Delivery Advice) ----------------
  app.get('/api/orders/search', requireAuth, (req, res) => {
    const q = String(req.query.q || '').trim();
    if (!/^\d{8}$/.test(q)) {
      res.status(400).json({ error: 'The number must be 8 digits.' });
      return;
    }
    const hits = findOrdersByNumber(q);
    const enriched = hits.map((ord) => ({
      ...ord,
      remaining: remainingForOrder(ord.header.order_no, ord.items),
    }));
    res.json({ orders: enriched });
  });

  // ---------------- Orders Database (Admin Only) ----------------
  app.get('/api/orders', requireAuth, requireAdmin, (_req, res) => {
    const orders = listMergedOrders();
    const delivered = deliveredByOrderMap();
    res.json({ orders, delivered });
  });

  app.post('/api/orders', requireAuth, requireAdmin, (req, res) => {
    try {
      const { header, items, pdfBase64 } = req.body as {
        header: OrderHeader;
        items: OrderItem[];
        pdfBase64?: string;
      };
      if (!header?.order_no || !/^\d{8}$/.test(header.order_no.trim())) {
        res.status(400).json({ error: 'Work order / Original Order # must be 8 digits.' });
        return;
      }
      if (!Array.isArray(items) || items.length === 0) {
        res.status(400).json({ error: 'No items to save.' });
        return;
      }
      const pdfBuf = pdfBase64 ? Buffer.from(pdfBase64, 'base64') : null;
      const merged = saveOrderDocument({ ...header, order_no: header.order_no.trim() }, items, pdfBuf);
      res.json({ order: merged });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to save order' });
    }
  });

  app.put('/api/orders/:orderNo', requireAuth, requireAdmin, (req, res) => {
    try {
      const { header, items } = req.body as { header: Partial<OrderHeader>; items: OrderItem[] };
      const updated = updateMergedOrderManual(req.params.orderNo, header || {}, items || []);
      res.json({ order: updated });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to update order' });
    }
  });

  app.delete('/api/orders/:orderNo', requireAuth, requireAdmin, (req, res) => {
    try {
      deleteMergedOrder(req.params.orderNo);
      res.json({ ok: true });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to delete order' });
    }
  });

  app.delete('/api/orders/:orderNo/sources/:sourceId', requireAuth, requireAdmin, (req, res) => {
    try {
      const updated = removeOrderSource(req.params.orderNo, req.params.sourceId);
      res.json({ ok: true, order: updated });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to remove source' });
    }
  });

  // ---------------- Delivery Advices (User & Admin) ----------------
  app.get('/api/advices', requireAuth, (_req, res) => {
    const advices = listAdvices();
    const orders = listMergedOrders();
    const orderByNo: Record<string, (typeof orders)[number]> = {};
    for (const o of orders) {
      orderByNo[o.header.order_no] = o;
    }

    const enriched = advices.map((rec) => {
      const ord = orderByNo[rec.order_no] || null;
      const remaining = ord ? remainingForOrder(ord.header.order_no, ord.items, rec.da_no) : null;
      return {
        ...rec,
        order: ord,
        remaining,
      };
    });
    res.json({ advices: enriched });
  });

  app.post('/api/advices', requireAuth, (req: AuthedRequest, res) => {
    try {
      const rec = req.body as DeliveryAdviceRecord;
      if (!rec.da_no || !/^[A-Za-z0-9_-]+$/.test(rec.da_no)) {
        res.status(400).json({ error: 'Delivery Advice # must contain only letters, numbers, - or _.' });
        return;
      }
      if (!Array.isArray(rec.lines) || rec.lines.length === 0) {
        res.status(400).json({ error: 'Select at least one item.' });
        return;
      }
      if (adviceExists(rec.da_no) && !req.body.allowOverwrite) {
        res.status(409).json({ error: `${rec.da_no} is already saved. Open it in Saved Delivery Advices to edit it.` });
        return;
      }
      saveAdvice({
        ...rec,
        created: rec.created || new Date().toISOString().slice(0, 19),
        created_by: req.authUser?.name || '',
      });
      res.json({ ok: true, da_no: rec.da_no });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to save advice' });
    }
  });

  app.put('/api/advices/:daNo', requireAuth, (req, res) => {
    try {
      const oldDa = req.params.daNo;
      const rec = req.body as DeliveryAdviceRecord;
      if (!rec.da_no || !/^[A-Za-z0-9_-]+$/.test(rec.da_no)) {
        res.status(400).json({ error: 'Invalid Delivery Advice #.' });
        return;
      }
      if (rec.da_no !== oldDa && adviceExists(rec.da_no)) {
        res.status(409).json({ error: `${rec.da_no} is already used by another delivery advice.` });
        return;
      }
      saveAdvice(rec, oldDa);
      res.json({ ok: true, da_no: rec.da_no });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to update advice' });
    }
  });

  app.delete('/api/advices/:daNo', requireAuth, (req, res) => {
    try {
      deleteAdvice(req.params.daNo);
      res.json({ ok: true });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Failed to delete advice' });
    }
  });

  // ---------------- PDF Generation ----------------
  app.post('/api/pdf/generate', requireAuth, async (req, res) => {
    try {
      const { details, rows } = req.body as {
        details: {
          dn_no: string;
          order_no: string;
          customer: string;
          project: string;
          reference: string;
          destination: string;
          mode: string;
          terms: string;
          delivery_date: string;
          truck: string;
          driver: string;
          signature?: string;
        };
        rows: Array<{
          item_no: number;
          ref: string;
          description: string;
          qty: number;
          width: number;
          height: number;
        }>;
      };
      const pdfBuf = await buildDeliveryAdvicePdf(details, rows);
      const safeName = (details.dn_no || 'NEW').replace(/[^A-Za-z0-9_-]/g, '_');
      const safeOrder = (details.order_no || 'ORDER').replace(/[^A-Za-z0-9_-]/g, '_');
      res.setHeader('Content-Type', 'application/pdf');
      res.setHeader('Content-Disposition', `attachment; filename="DELIVERY_ADVICE_${safeName}_${safeOrder}.pdf"`);
      res.send(pdfBuf);
    } catch (err) {
      res.status(500).json({ error: err instanceof Error ? err.message : 'PDF generation failed' });
    }
  });

  // ---------------- Backup & Restore (Admin Only) ----------------
  app.get('/api/backup/download', requireAuth, requireAdmin, async (_req, res) => {
    try {
      const zipBuf = await createBackupZip();
      const today = new Date().toISOString().slice(0, 10).replace(/-/g, '');
      res.setHeader('Content-Type', 'application/zip');
      res.setHeader('Content-Disposition', `attachment; filename="delivery_advice_backup_${today}.zip"`);
      res.send(zipBuf);
    } catch (err) {
      res.status(500).json({ error: err instanceof Error ? err.message : 'Backup failed' });
    }
  });

  app.post('/api/backup/restore', requireAuth, requireAdmin, async (req, res) => {
    try {
      const { base64 } = req.body as { base64?: string };
      if (!base64) {
        res.status(400).json({ error: 'Missing ZIP data' });
        return;
      }
      const count = await restoreBackupZip(Buffer.from(base64, 'base64'));
      res.json({ ok: true, count });
    } catch (err) {
      res.status(400).json({ error: err instanceof Error ? err.message : 'Restore failed' });
    }
  });

  // ---------------- Vite / Static Serving ----------------
  const isProd = process.env.NODE_ENV === 'production';
  const distDir = path.resolve(process.cwd(), 'dist');

  if (!isProd || !fs.existsSync(distDir)) {
    const vite = await createViteServer({
      server: { middlewareMode: true },
      appType: 'spa',
    });
    app.use(vite.middlewares);
  } else {
    app.use(express.static(distDir));
    app.get('*', (_req, res) => {
      res.sendFile(path.join(distDir, 'index.html'));
    });
  }

  app.listen(PORT, '0.0.0.0', () => {
    console.log(`Delivery Advice server listening on http://localhost:${PORT}`);
  });
}

startServer().catch((err) => {
  console.error('Failed to start server:', err);
  process.exit(1);
});
