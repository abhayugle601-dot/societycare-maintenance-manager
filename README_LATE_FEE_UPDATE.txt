SOCIETY MAINTENANCE APP - LATE FEE UPDATE

WHAT CHANGED
- Adds a one-time Rs. 50 late fee for each selected pending bill from an older month.
- For the current month, the late fee is Rs. 0 before the 10th and Rs. 50 from the 10th onward.
- A bill whose late fee has already been paid is not charged again.
- The fee is stored separately from maintenance paid_amount and is allocated per bill.
- Member dashboard shows month-wise maintenance due, late fee, and total payable.
- UPI payment request and Razorpay checkout show the same month-wise breakdown.
- Cash, UPI QR request, and Razorpay checkout all use the server-calculated total.
- Receipts (web and PDF), manager bill listing, and outstanding report show the fee.
- Database changes are additive: bills.late_fee_paid and payment_allocations.late_fee_amount.
  Existing member, bill, and payment records are retained.

INSTALLATION (WINDOWS POWERSHELL)
1. Stop the running Flask app.
2. Back up your existing society.db and the whole application folder.
3. Extract this ZIP into a temporary folder.
4. Copy app.py and the templates folder into your existing application folder,
   replacing the corresponding source files. Keep your existing .env,
   society.db, service-account.json, static folder, and other local files.
5. Activate your existing virtual environment and install dependencies if needed:
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r requirements-payment-update.txt
6. Start the app from its application folder:
   python app.py

DATABASE MIGRATION
On startup with `python app.py`, init_db() adds the two new columns if missing.
The migration does not delete or recreate the database. Keep a backup before first run.

IMPORTANT
- UPI QR is a separate member payment option alongside Razorpay and Cash. It uses
  the fixed SOCIETY_UPI_ID and SOCIETY_UPI_NAME values from the local .env file.
  Each QR contains the server-calculated amount and a unique payment request reference.
- After checking the matching credit in the society bank account, the manager uses
  one button: Confirm Payment & Generate Receipt. UTR entry is optional, not required.
  The app then allocates the payment, marks the selected bills paid, creates the receipt,
  and attempts the Google Sheets sync. The manager must not confirm based only on a
  member screenshot or claim. This fixed-UPI QR flow does not independently verify
  bank credit; the manager's confirmation is the approval step.
- This update does not add a Razorpay QR Codes API/webhook integration. Existing
  Razorpay Checkout remains available and charges the server-calculated total.
- Configure SOCIETY_UPI_ID and SOCIETY_UPI_NAME in the existing local .env file.
  Example format only: SOCIETY_UPI_ID=your-society-upi-id@bankhandle. Do not send
  actual credentials or banking secrets in chat.
- Test the Cash option, then use a small real UPI payment and verify the member
  bill list, manager pending-payment list, one-click confirmation, receipt, and manager
  outstanding report before using it for regular collections.
- Do not share .env, Razorpay secrets, Google service-account JSON, or society.db.

AUDIT FIXES INCLUDED IN THIS REVISED PACKAGE
- Added the missing Google Sheets connection-test helper used by the manager button.
- Added the missing /manager/sheets setup page route.
- Removed automatic insertion of a November 2026 sample bill into an existing database.
- Fixed the legacy receipt template so all shipped Jinja templates parse.
- Fixed the single-bill payment page to submit through the same server-validated multi-bill payment workflow.
- Flask debug mode is off by default; set FLASK_DEBUG=1 only for local development.

VALIDATION PERFORMED IN THE BUILD ENVIRONMENT
- Python syntax compilation passed.
- All 22 Jinja templates parsed successfully.
- Every url_for endpoint referenced by templates has a matching Flask route.
- Seven late-fee rule tests passed, including the 8th, 10th, older month, future month,
  already-paid fee, and fully-paid maintenance cases.

NOT VERIFIED HERE
- Full Flask HTTP/browser workflow, because Flask, gspread, google-auth, and razorpay
  could not be installed in the isolated build environment.
- Live Razorpay checkout/capture and Google Sheets access; these require the society's
  own test credentials, public configuration, and network access.
- Actual database migration against the society's production society.db; back up first.

PAYMENT TIMING NOTE
- The late fee is calculated server-side when the payment request is created. For UPI QR,
  the manager must verify the actual bank credit before confirming. If a QR is created
  before the 10th but the member pays after the 10th, the app currently has no bank feed
  to determine the actual UPI payment timestamp automatically. Confirm the bank date
  and do not treat this manual QR flow as automatic bank verification.

UPI QR MANAGER CONFIRMATION UPDATE
- The manager confirmation form no longer requires typing a UTR. After verifying the
  amount and request reference in the bank statement, the manager clicks the single
  Confirm Payment & Generate Receipt button.
- The receipt identifies UPI QR payments as manager-confirmed bank credits. If a UTR
  is available, the existing route can still accept it as an optional form value.


Cash option update (18 Dec 2026): The member-facing payment option is labelled Cash and displayed in red. New transactions are stored as CASH and appear as Cash in receipts, payment history, manager reports and Google Sheets. Existing historical records with the former internal DEMO value remain unchanged in the database and are displayed as Cash for backward compatibility. The existing immediate-confirmation behavior is retained; this label-only change does not add a separate manager cash-verification workflow.
