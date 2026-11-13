CREATE TABLE IF NOT EXISTS bookings (
    order_id INTEGER PRIMARY KEY REFERENCES inquiries(id) ON DELETE CASCADE,
    sheet_title TEXT,
    row_number INTEGER,
    phone_normalized TEXT NOT NULL,
    telegram_id INTEGER,
    visit_start_dt INTEGER,
    visit_end_dt INTEGER,
    total_amount INTEGER NOT NULL,
    status TEXT NOT NULL,
    rating INTEGER CHECK(rating BETWEEN 1 AND 5),
    rating_synced INTEGER NOT NULL DEFAULT 0,
    service TEXT NOT NULL,
    created_at INTEGER NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS bookings_phone ON bookings(phone_normalized);
CREATE INDEX IF NOT EXISTS bookings_telegram ON bookings(telegram_id);
CREATE TABLE IF NOT EXISTS manual_bookings (
    sheet_title TEXT NOT NULL,
    row_number INTEGER NOT NULL,
    phone_normalized TEXT NOT NULL,
    visit_end_dt INTEGER,
    total_amount INTEGER NOT NULL,
    status TEXT NOT NULL,
    PRIMARY KEY(sheet_title,row_number)
) STRICT;
CREATE INDEX IF NOT EXISTS manual_bookings_phone ON manual_bookings(phone_normalized);
CREATE TABLE IF NOT EXISTS booking_messages (
    order_id INTEGER NOT NULL REFERENCES bookings(order_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    job_id INTEGER REFERENCES delivery_jobs(id) ON DELETE SET NULL,
    PRIMARY KEY(order_id,kind)
) STRICT;
CREATE INDEX IF NOT EXISTS booking_messages_job ON booking_messages(job_id);
