from sqlalchemy import text
from app.database import db

#nie ma DELIMITER bo jest potrzebny jedynie w konsoli phpMyAdmin
def create_sql_views_and_procedures() -> None:
    db.session.execute(text("""
        CREATE OR REPLACE VIEW v_therapist_revenue_summary AS
        SELECT
            t.therapist_id,
            u.first_name,
            u.last_name,
            sp.name AS specialization_name,
            COUNT(r.reservation_id) AS confirmed_visits_count,
            COALESCE(SUM(p.amount), 0) AS total_revenue
        FROM therapists t
        JOIN users u ON t.user_id = u.user_id
        JOIN therapist_specializations ts ON t.therapist_id = ts.therapist_id
        JOIN specializations sp ON ts.specialization_id = sp.specialization_id
        JOIN reservations r ON ts.therapist_specialization_id = r.therapist_specialization_id
        JOIN payments p ON r.reservation_id = p.reservation_id
        WHERE r.status IN ('CONFIRMED', 'COMPLETED')
          AND p.status = 'PAID'
          AND r.is_active = 1
        GROUP BY t.therapist_id, u.first_name, u.last_name, sp.name
        HAVING COUNT(r.reservation_id) >= 1 AND SUM(p.amount) > 0;
    """))

    db.session.execute(text("DROP PROCEDURE IF EXISTS expire_unpaid_reservations;"))
    db.session.execute(text("""
        CREATE PROCEDURE expire_unpaid_reservations()
        BEGIN
            UPDATE reservations
            SET status = 'EXPIRED',
                is_active = 0
            WHERE status = 'PENDING'
              AND hold_expires_at IS NOT NULL
              AND hold_expires_at < NOW()
              AND is_active = 1;

            UPDATE payments p
            JOIN reservations r ON p.reservation_id = r.reservation_id
            SET p.status = 'CANCELLED',
                p.is_active = 0
            WHERE r.status = 'EXPIRED'
              AND p.status = 'PENDING';
        END;
    """))
    db.session.commit()