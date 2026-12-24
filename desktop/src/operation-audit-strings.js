export const operationAuditStrings = {
  en: {
    operation_completed_effects: 'Starting again may repeat the confirmed actions in {steps}. A host write is listed only after explicit acceptance or a valid reply accepted by a successful step. The list may be incomplete. A missing name proves nothing. Resends, retries and cleanup never use this list.',
    audit_result_title: 'Audit result could not be saved',
    audit_result_accepted: 'This request was accepted. Its audit result could not be written; the original receipt is saved. Do not send it again.',
    audit_result_error: 'The request returned an error. The original error is saved, but its audit result could not be written. Read this operation before deciding what to do next.',
    audit_result_unknown: 'The request may have been sent. Its result was unknown when the audit result could not be written. Read this operation’s current receipt; do not resend.',
    audit_result_repair: 'Check the original operation and repair the audit storage.',
  },
  'zh-TW': {
    operation_completed_effects: '重新執行可能會重複步驟 {steps} 中已確認的動作。主機寫入須獲明確確認，或由成功的步驟接受有效回覆，才會列出。清單可能不完整，缺少名稱無法證明動作未發生。重送、重試與清理都不使用這份清單。',
    audit_result_title: '稽核結果未能儲存',
    audit_result_accepted: '此請求已被接受，但稽核結果未能寫入；原回執已保留。請勿再次傳送。',
    audit_result_error: '此請求已回覆錯誤。原錯誤已保留，但稽核結果未能寫入。請先查看此操作，再決定後續處理。',
    audit_result_unknown: '請求可能已送出；稽核結果未能寫入時，結果尚未確定。請查看此操作目前的回執，勿重新傳送。',
    audit_result_repair: '請查看原操作並修復稽核儲存。',
  },
};
