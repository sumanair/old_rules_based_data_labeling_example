# NOTE: THIS IS AN OLD REPO  
## ONLY FOR DATA SCIENTISTS INTERESTED IN LABELING TRAINING DATA  

The only folder of relevance in this project for Honda is **`src/s20_label/`**.  

Other parts of the repo — including `s10_generate/` and the protobuf definitions — are **outdated**.  
Our data generation approach and protobuf schema have since evolved significantly, so please **do not rely on them here**.  

If you are working on labeling car data and piping it in as Protobuf/JSONL, `src/s20_label/` may be useful.  
It provides a **snapshot-in-time example** of how we approached labeling — not a production-ready labeler.  
The goal is to share the **concepts**, not a perfect implementation.  

Specifically, it illustrates how labels were built in stages:  

* **Low-level → Mid-level → High-level patterns**  
This layered approach ultimately supported scenario recognition.  

**_Please ignore all other content in this repo._**

The active ML training project you should refer to is here:  
[https://github.com/sumanair/honda-ai-data-and-models.git](https://github.com/sumanair/honda-ai-data-and-models.git)  

In that newer project:  
* Data generation for positive and negative patterns is already embedded.  
* Labels are generated directly, without layered rule-based buildup.  
* Protobuf schema is current and aligned with the SoC sandbox.  

---

### Why Share This?  
Honda is in the process of **building skills** and creating an **initial sandbox** for working with car data.  
This repo is shared in that spirit — as an early conceptual reference.  
It shows how layered labeling was originally explored when the assumption was that training would be based on car data streamed via the front end and received as Protobuf/JSONL.  

This repo should be treated as **reference-only**.  
