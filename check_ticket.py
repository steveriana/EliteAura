"""
Elite Aura ticket checker.
Run:  python check_ticket.py you@example.com
Shows why a guest does or does not have a ticket.
"""
import sys
from database import get_connection


def main():
    if len(sys.argv) < 2:
        print("Usage: python check_ticket.py <email>")
        return

    email = sys.argv[1].strip().lower()
    connection = get_connection()

    try:
        user = connection.execute(
            "SELECT id, full_name FROM users WHERE email = ?", (email,)
        ).fetchone()

        if user is None:
            print("No account with that email.")
            return

        print(f"Account: {user['full_name']} (id {user['id']})")

        reg = connection.execute(
            "SELECT status, terms_accepted FROM registrations WHERE user_id = ?",
            (user["id"],),
        ).fetchone()
        if reg:
            print(f"Registration: {reg['status']}, terms accepted: {bool(reg['terms_accepted'])}")
        else:
            print("Registration: NONE")

        payments = connection.execute(
            """SELECT id, amount, phone_number, status, result_description,
                      callback_received_at, mpesa_receipt, created_at
               FROM payments WHERE user_id = ? ORDER BY id""",
            (user["id"],),
        ).fetchall()

        if not payments:
            print("Payments: NONE. No M-Pesa request was ever created.")
        for p in payments:
            print(
                f"Payment #{p['id']}: KSh {p['amount']}, {p['status']}, "
                f"phone {p['phone_number']}, receipt {p['mpesa_receipt']}, "
                f"callback received: {p['callback_received_at'] or 'NO'}, "
                f"note: {p['result_description'] or '-'}"
            )

        tickets = connection.execute(
            "SELECT ticket_number, status FROM tickets WHERE user_id = ?",
            (user["id"],),
        ).fetchall()
        if not tickets:
            print("Tickets: NONE")
        for t in tickets:
            print(f"Ticket {t['ticket_number']}: {t['status']}")

        print()
        if tickets:
            print("RESULT: a ticket exists. Open /ticket while logged in.")
        elif any(p["status"] == "pending" and not p["callback_received_at"] for p in payments):
            print("RESULT: payment is pending and Safaricom's callback never arrived "
                  "(the callback URL must be public HTTPS and reachable).")
        elif any(p["status"] == "failed" for p in payments):
            print("RESULT: payment failed or was cancelled. Check the note above.")
        elif not payments:
            print("RESULT: no payment yet. Complete checkout, then pay on /payment.")
        else:
            print("RESULT: payment exists but no ticket. Check the server console for "
                  "'[Elite Aura callback] REJECTED' lines.")
    finally:
        connection.close()


if __name__ == "__main__":
    main()
