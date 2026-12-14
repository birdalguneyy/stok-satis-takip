'use strict';

const crypto = require('crypto');

/**
 * Future Local AI Product-Movement Detection Bridge (Section 13).
 * Architecture-ready contract for a separate worker process (OpenCV + YOLO + ByteTrack + FFmpeg + Shelf ROI).
 *
 * STRICT RULES:
 * - Differentiates ordinary human walking/passing/browsing (IGNORED — creates NO product movement event)
 *   from actual product-shelf interactions (product_taken, product_placed, bag_carried, product_relocated).
 * - NEVER fakes live detections.
 * - NEVER auto-deducts stock from camera detections.
 * - NEVER auto-accuses staff; low-confidence events are flagged 'needs_review'.
 * - NEVER uploads videos into Firestore documents (stores local clip path/ref only).
 */
const ALLOWED_MOVEMENT_TYPES = [
  'product_taken_from_shelf',
  'product_placed_on_shelf',
  'mama_bag_carried',
  'product_relocated_shelf'
];

const IGNORED_HUMAN_ACTIVITIES = [
  'human_walking',
  'human_passing_shelf',
  'human_looking_at_product'
];

class AiVisionBridge {
  constructor(options = {}) {
    this.settingsStore = options.settingsStore;
    this.workerRunning = false;
  }

  getStatus() {
    return {
      id: 'local_ai_vision',
      label: 'Yerel Yapay Zekâ Ürün Hareketi Algılama',
      architecture: 'Ayrı Worker Süreci (OpenCV + YOLO + ByteTrack + FFmpeg + Raf ROI)',
      workerRunning: false,
      status: 'not_configured',
      statusLabel: 'Yapılandırılmadı (Gelecek Faz Hazır)',
      supportedMovementTypes: ALLOWED_MOVEMENT_TYPES,
      ignoredHumanActivities: IGNORED_HUMAN_ACTIVITIES,
      safeguards: {
        autoStockDeduction: false,
        autoStaffAccusation: false,
        biometricFaceRecognition: false,
        firestoreVideoUpload: false
      }
    };
  }

  validateProductMovementEvent(raw) {
    if (!raw || typeof raw !== 'object') return { valid: false, reason: 'Geçersiz olay verisi' };
    if (IGNORED_HUMAN_ACTIVITIES.includes(raw.movement_type)) {
      return { valid: false, ignored: true, reason: 'Normal insan hareketi ürün hareketi oluşturmaz.' };
    }
    if (!ALLOWED_MOVEMENT_TYPES.includes(raw.movement_type)) {
      return { valid: false, reason: `Desteklenmeyen hareket türü: ${raw.movement_type}` };
    }
    const confidence = Number(raw.confidence_score || 0);
    return {
      valid: true,
      event: {
        event_uuid: raw.event_uuid || crypto.randomUUID(),
        occurred_at: raw.occurred_at || new Date().toISOString(),
        camera_id: String(raw.camera_id || 'tapo-c200-main'),
        shelf_zone_id: String(raw.shelf_zone_id || 'roi-unassigned'),
        movement_type: raw.movement_type,
        product_class: raw.product_class ? String(raw.product_class) : null,
        confidence_score: Math.max(0, Math.min(1, confidence)),
        pre_event_video_ref: raw.pre_event_video_ref ? String(raw.pre_event_video_ref) : null,
        post_event_video_ref: raw.post_event_video_ref ? String(raw.post_event_video_ref) : null,
        linked_sale_id: raw.linked_sale_id || null,
        sale_match_status: raw.sale_match_status || 'unmatched', // 'matched' | 'unmatched' | 'pending_window'
        admin_review_status: confidence < 0.7 ? 'needs_review_low_confidence' : 'pending_review'
      }
    };
  }
}

module.exports = {
  AiVisionBridge,
  ALLOWED_MOVEMENT_TYPES,
  IGNORED_HUMAN_ACTIVITIES
};
