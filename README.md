```text
flipkart_reviews/core.py
```
 
---
 
# 30. Git Safety
 
Never commit local browser sessions or scraped databases.
 
Recommended `.gitignore` entries:
 
```gitignore
# Python
.venv/
__pycache__/
*.pyc
 
# Browser sessions
chrome_profile/
browser_profile/
browser_profile_chrome/
 
# Amazon data
output/
debug/
 
# Flipkart data
output_flipkart/
debug_flipkart/
 
# Generated files
*.db
*.db.bak
*.xlsx
*.log
 
# Diagnostic files
portal_inspect.json
diagnose_report.txt
flipkart_inspect*.json
sort_*.json
```
 
The Chrome profile may contain active login cookies and must never be committed.
 
---
 
# 31. Tests
 
Run offline tests with:
 
```powershell
python -m unittest discover -s tests -v
```
 
Tests use synthetic pages and fake browser sessions wherever possible.
 
They do not guarantee that Amazon or Flipkart have not changed their live page structure.
 
Always validate a new scraper version on one product with a small page limit before starting a large batch.
 
---
 
# 32. Important Disclaimer
 
Amazon and Flipkart may restrict automated access, limit accessible review history, change page structures, or introduce additional verification.
 
The number of reviews shown by a marketplace does not guarantee that every review is available through its public review interface.
 
Use conservative limits, monitor browser behavior during runs, and comply with the platform's applicable terms and policies.
 
This project does not solve CAPTCHAs, OTPs or other authentication challenges automatically.
