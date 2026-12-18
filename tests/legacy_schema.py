"""3.3.12 及更早版本的全文索引 DDL，供升级测试构造旧库。"""

LEGACY_FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS clipboard_fts USING fts5(
    text_content, preview, content='clipboard_items', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS clipboard_ai AFTER INSERT ON clipboard_items BEGIN
    INSERT INTO clipboard_fts(rowid, text_content, preview)
    VALUES (new.id, new.text_content, new.preview);
END;
CREATE TRIGGER IF NOT EXISTS clipboard_ad AFTER DELETE ON clipboard_items BEGIN
    INSERT INTO clipboard_fts(clipboard_fts, rowid, text_content, preview)
    VALUES ('delete', old.id, old.text_content, old.preview);
END;
CREATE TRIGGER IF NOT EXISTS clipboard_au AFTER UPDATE ON clipboard_items BEGIN
    INSERT INTO clipboard_fts(clipboard_fts, rowid, text_content, preview)
    VALUES ('delete', old.id, old.text_content, old.preview);
    INSERT INTO clipboard_fts(rowid, text_content, preview)
    VALUES (new.id, new.text_content, new.preview);
END;
"""
