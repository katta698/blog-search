locals {
  indexer_zip = "${path.module}/../dist/indexer.zip"
  query_zip   = "${path.module}/../dist/query.zip"
}

# ── Indexer Lambda ──────────────────────────────────────────────────────────

resource "aws_lambda_function" "indexer" {
  function_name    = "blog-search-indexer"
  role             = aws_iam_role.indexer.arn
  runtime          = "python3.12"
  handler          = "handler.lambda_handler"
  filename         = local.indexer_zip
  source_code_hash = filebase64sha256(local.indexer_zip)
  # 300s was the ceiling 59 consecutive runs died on, writing nothing, while
  # the index sat 13 days stale. Concurrency in the handler is the fix; this is
  # headroom. Memory buys vCPU, and parsing 500+ pages is CPU-bound.
  timeout          = 900
  memory_size      = 1536

  environment {
    variables = {
      INDEX_BUCKET    = aws_s3_bucket.index.id
      RSS_FEED_URL    = var.rss_feed_url
      AWS_REGION_NAME = var.aws_region
    }
  }
}

resource "aws_cloudwatch_log_group" "indexer" {
  name              = "/aws/lambda/${aws_lambda_function.indexer.function_name}"
  retention_in_days = 7
}

# ── Query Lambda ────────────────────────────────────────────────────────────

resource "aws_lambda_function" "query" {
  function_name    = "blog-search-query"
  role             = aws_iam_role.query.arn
  runtime          = "python3.12"
  handler          = "handler.lambda_handler"
  filename         = local.query_zip
  source_code_hash = filebase64sha256(local.query_zip)
  timeout          = 30

  # 1769MB is where Lambda gives a function one whole vCPU. This is not about
  # memory headroom, it is about CPU: every question parses a 36.8MB index on a
  # cold container and then scores 1,526 vectors of 1,024 dimensions in pure
  # Python, and at 256MB that runs on roughly a sixth of a vCPU.
  #
  # Measured on the live endpoint before the change:
  #
  #     cold   11,294 / 11,762 ms   of which init was only ~550ms
  #     warm    3,346 /  3,658 ms
  #
  # The cold number was never a cold start. Init is half a second; the rest was
  # the handler itself, reading and parsing that index. Raising memory does not
  # change the bill much either way -- the price is per GB-second, so paying 6.9
  # times the rate for roughly a sixth of the duration is close to a wash, and
  # it removes a real risk: max memory used was 206MB of 256MB, which is not
  # much of a margin in front of a file that grows with every post.
  memory_size = 1769

  environment {
    variables = {
      INDEX_BUCKET    = aws_s3_bucket.index.id
      AWS_REGION_NAME = var.aws_region
      FEEDBACK_TABLE  = aws_dynamodb_table.feedback.name
      FEEDBACK_TOPIC  = aws_sns_topic.feedback.arn
      CACHE_TABLE     = aws_dynamodb_table.answer_cache.name
    }
  }
}

resource "aws_cloudwatch_log_group" "query" {
  name              = "/aws/lambda/${aws_lambda_function.query.function_name}"
  retention_in_days = 7
}

# ── API Gateway permission to invoke query Lambda ───────────────────────────

resource "aws_lambda_permission" "api_gateway_query" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.query.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.search.execution_arn}/*/*/search"
}

resource "aws_lambda_permission" "api_gateway_summary" {
  statement_id  = "AllowAPIGatewayInvokeSummary"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.query.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.search.execution_arn}/*/*/summary"
}

# Every route needs its own permission: the source_arn is scoped to the path,
# so adding a route without one gets the route wired correctly and then denied
# at invoke time. API Gateway answers {"message":"Internal Server Error"} and
# the Lambda is never reached, so nothing appears in its log either -- the
# failure looks like a broken function rather than a missing grant.
resource "aws_lambda_permission" "api_gateway_feedback" {
  statement_id  = "AllowAPIGatewayInvokeFeedback"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.query.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.search.execution_arn}/*/*/feedback"
}
