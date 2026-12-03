FROM python:3.13-alpine
RUN pip install --no-cache-dir 'websockets>=15,<17'
COPY driver.py /driver.py
CMD ["python", "/driver.py"]
