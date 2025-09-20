import json
import os
import boto3
import uuid
from datetime import datetime, timezone
import urllib.parse
import re
import logging

# logging
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# AWS clients (Lambda will pick up region from environment)
s3 = boto3.client('s3')
textract = boto3.client('textract')
dynamodb = boto3.resource('dynamodb')
ses = boto3.client('ses')

# Environment variables
DYNAMODB_TABLE = os.environ.get('DYNAMODB_TABLE', 'Receipts')
SES_SENDER_EMAIL = os.environ.get('SES_SENDER_EMAIL', 'your-email@example.com')
SES_RECIPIENT_EMAIL = os.environ.get('SES_RECIPIENT_EMAIL', 'recipient@example.com')

table = dynamodb.Table(DYNAMODB_TABLE)


def extract_amount_from_text(text):
    """
    Try to extract a likely 'total' amount from the text.
    Strategy:
      1. Look for lines containing keywords like 'total', 'amount', 'grand total' followed by a number.
      2. Otherwise, find all currency-like numbers and return the largest (heuristic).
    Returns amount as string or None.
    """
    # common keywords
    pattern_keyword = re.compile(
        r'(?i)(total|amount due|amount|grand total|balance due|net amount|payable)[:\s]*₹?\$?\s*([0-9\.,]+)',
        re.IGNORECASE,
    )
    m = pattern_keyword.search(text)
    if m:
        amt = m.group(2)
        return amt.replace(',', '')

    # fallback: find all monetary-looking numbers (with optional ₹ or $)
    numbers = re.findall(r'₹?\$?\s*([0-9]{1,3}(?:[,0-9]*)(?:\.[0-9]{1,2})?)', text)
    cleaned = []
    for n in numbers:
        try:
            cleaned.append(float(n.replace(',', '')))
        except:
            continue
    if cleaned:
        # return the largest number as heuristic for 'total'
        return f"{max(cleaned):.2f}"
    return None


def lambda_handler(event, context):
    logger.info("Event received: %s", json.dumps(event))
    try:
        # Basic guard for S3 event structure
        record = event['Records'][0]
        bucket = record['s3']['bucket']['name']
        # decode key (handles spaces and +)
        key = urllib.parse.unquote_plus(record['s3']['object']['key'])
    except Exception as e:
        logger.exception("Invalid event format or missing S3 info.")
        return {"statusCode": 400, "body": f"Invalid event format: {str(e)}"}

    logger.info("Processing file s3://%s/%s", bucket, key)

    # Verify object exists
    try:
        s3.head_object(Bucket=bucket, Key=key)
        logger.info("S3 object verified.")
    except Exception as e:
        logger.exception("S3 object does not exist or access denied.")
        return {"statusCode": 404, "body": f"S3 object not found or access denied: {str(e)}"}

    # Call Textract (synchronous) - good for image files (png/jpg). For PDFs > use async StartDocumentTextDetection.
    try:
        textract_response = textract.detect_document_text(
            Document={'S3Object': {'Bucket': bucket, 'Name': key}}
        )
        logger.info("Textract response received.")
    except textract.exceptions.InvalidS3ObjectException as e:
        logger.exception("Textract invalid S3 object.")
        return {"statusCode": 400, "body": f"Textract invalid S3 object: {str(e)}"}
    except Exception as e:
        logger.exception("Textract detect_document_text failed.")
        # If the file is a multi-page PDF, note that synchronous Textract won't work; user should use async API.
        return {
            "statusCode": 500,
            "body": f"Textract error: {str(e)}. If this is a PDF/multi-page doc consider using asynchronous Textract (StartDocumentTextDetection)."
        }

    # Collect lines
    lines = []
    for block in textract_response.get('Blocks', []):
        if block.get('BlockType') == 'LINE':
            lines.append(block.get('Text', ''))
    extracted_text = "\n".join(lines).strip()
    logger.info("Extracted text length: %d", len(extracted_text))

    # Try to extract a total amount
    total_amount = extract_amount_from_text(extracted_text)
    logger.info("Extracted total_amount: %s", str(total_amount))

    # Prepare item for DynamoDB (store amount as string to avoid Decimal issues)
    item = {
        "receipt_id": str(uuid.uuid4()),
        "s3_bucket": bucket,
        "s3_key": key,
        "extracted_text": extracted_text,
        "total_amount": str(total_amount) if total_amount is not None else None,
        "processed_at": datetime.now(timezone.utc).isoformat(),
    }

    # Write to DynamoDB
    try:
        # remove None values as DynamoDB doesn't accept them
        item_to_put = {k: v for k, v in item.items() if v is not None}
        table.put_item(Item=item_to_put)
        logger.info("Saved item to DynamoDB table %s", DYNAMODB_TABLE)
    except Exception as e:
        logger.exception("Failed to write to DynamoDB.")
        return {"statusCode": 500, "body": f"DynamoDB put_item failed: {str(e)}"}

    # Send email via SES (simple notification)
    try:
        subject = f"Receipt processed: {os.path.basename(key)}"
        body_text = (
            f"Receipt processed from s3://{bucket}/{key}\n\n"
            f"Detected total amount: {item.get('total_amount')}\n\n"
            f"Receipt ID: {item['receipt_id']}\n\n"
            "If you need the full extracted text, check the DynamoDB entry."
        )
        ses.send_email(
            Source=SES_SENDER_EMAIL,
            Destination={"ToAddresses": [SES_RECIPIENT_EMAIL]},
            Message={
                "Subject": {"Data": subject},
                "Body": {"Text": {"Data": body_text}},
            },
        )
        logger.info("SES email sent to %s", SES_RECIPIENT_EMAIL)
    except Exception as e:
        logger.exception("Failed to send SES email (continuing).")
        # do not fail the whole Lambda for email problems; we already saved to DB
        # Optionally, you could return a non-200 here depending on your needs.

    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "message": "Receipt processed",
                "receipt_id": item['receipt_id'],
                "s3_bucket": bucket,
                "s3_key": key,
                "total_amount": item.get('total_amount'),
            }
        ),
    }
