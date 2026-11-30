"""Process wheel startup files only in the managed CGI service interpreter."""
import os
import site

package_root = os.environ.get("CGI_SERVICE_PACKAGE_ROOT")
if package_root:
    site.addsitedir(package_root)
