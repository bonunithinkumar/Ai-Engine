from celery_worker import celery

@celery.task
def generate_pdf(summary_json):
    print("PDF Generation Started")
    print(summary_json["video_metadata"]["title"])