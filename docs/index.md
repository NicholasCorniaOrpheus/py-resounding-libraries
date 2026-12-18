# PyResLib

PyResLib is a Python package designed by the [Resounding Libraries](https://orpheusinstituut.be/en/projects/resounding-libraries) research cluster at Orpheus Instituut, Ghent.

The package's modules allow library staff to: 

- Connect several API services, such as [Transkribus](https://www.transkribus.org/), [Omeka S](https://omeka.org/s/), [ORCiD](https://orcid.org/), [Zenodo](https://help.zenodo.org/docs/) and Google Books, with their [Koha instance](https://koha-community.org/).
- Bulk edit records and export them in  and JSON format via Python.
- Enhance Koha authorities with statements and entities from [Wikidata](https://www.wikidata.org/).
- OCR transcriptions via [Kraken](https://kraken.re/main/index.html) and Transkribus.
- Conversion of MARC records using [pymarc](https://pymarc.readthedocs.io/en/latest/) to [BibTeX](https://en.wikipedia.org/wiki/BibTeX) and RDF format using [RDFlib](https://rdflib.readthedocs.io/en/7.1.1/index.html)
- Interaction with [Omeka S](https://omeka.org/s/) instance.

We have tried to make the functions and methods as modular as possible in order to be implemented by the user in their own scripts. Furthermore, we have provided the code with a comprehensive documentation and comments in order to make the code transparent to programmers with little experience with Python.

Do not hesitate to contact [Nicholas Cornia](https://orpheusinstituut.be/en/orpheus-research-centre/researchers/nicholas-cornia) or open issues in order to improve the package's code with new functionalities.