'use strict';

const crypto = require('crypto');

/**
 * Electronic Cash Drawer Adapter Interface (ESP32 USB Serial + Physical Open/Close Sensor).
 * CRITICAL DESIGN RULE (Section 12):
 * - No electronic cash drawer is currently connected; NEVER report as connected/active.
 * - Real drawer open/close state MUST be verified from the physical reed/hall sensor,
 *   NOT assumed solely from a software unlock command.
 */
class CashDrawerAdapter {
  constructor(options = {}) {
    this.settingsStore = options.settingsStore;
    this.store = options.store;
    this.connected = false;
    this.sensorState = 'unknown'; // 'closed' | 'open' | 'unknown'
    this.openedAt = null;
  }

  getStatus() {
    const port = String((this.settingsStore && this.settingsStore.get('drawerPort')) || '').trim();
    return {
      id: 'electronic_cash_drawer',
      label: 'Elektronik Para Çekmecesi (ESP32)',
      interface: 'ESP32 USB Serial (Kilit + Fiziksel Sensör)',
      configuredPort: port || null,
      connected: false,
      sensorState: this.sensorState,
      status: port ? 'disconnected' : 'not_configured',
      statusLabel: port ? 'Bağlı değil' : 'Yapılandırılmadı',
      capabilities: [
        'authorized_unlock_command',
        'physical_open_close_sensor_verification',
        'unauthorized_open_detection',
        'open_duration_measurement',
        'camera_event_correlation'
      ]
    };
  }

  buildEventSchema({ eventType, authorized = false, saleId = null, actor = null, openDurationMs = null, cameraClipRef = null }) {
    return {
      event_uuid: crypto.randomUUID(),
      hardware_type: 'electronic_cash_drawer',
      event_type: eventType, // 'drawer_opened_authorized' | 'drawer_opened_unauthorized' | 'drawer_closed' | 'drawer_disconnected'
      sensor_verified: false,
      authorized: Boolean(authorized),
      sale_id: saleId,
      actor_name: actor && actor.name ? actor.name : null,
      open_duration_ms: openDurationMs,
      camera_clip_ref: cameraClipRef,
      device_timestamp: new Date().toISOString()
    };
  }

  async requestAuthorizedOpen() {
    return {
      ok: false,
      status: 'not_configured',
      message: 'Elektronik para çekmecesi (ESP32) şu an kurulu/bağlı değil.'
    };
  }
}

module.exports = { CashDrawerAdapter };
