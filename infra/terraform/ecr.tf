# Image store for the API container. Tags are the git commit (immutable, so a tag always
# means the same image); images are scanned on push; only the last 10 are kept.
resource "aws_ecr_repository" "api" {
  name                 = "job-radar-api"
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "api" {
  repository = aws_ecr_repository.api.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 3 images (each is ~0.1-0.2 GB; 10 went past the 0.5 GB free tier)"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 3
      }
      action = { type = "expire" }
    }]
  })
}
